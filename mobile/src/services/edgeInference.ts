/**
 * On-Device Edge Embedding & Preference Inference Service for AURA Mobile.
 *
 * Supports:
 * 1. Native ONNX sentence-transformer inference via `onnxruntime-react-native`
 *    using a built-in WordPiece tokenizer + attention-masked mean pooling + L2 norm.
 * 2. Exact on-device execution of the user's synced PyTorch `PaperPreferenceNet`
 *    MLP weights and prototype centroid cosine similarity.
 * 3. Zero-network deterministic local fallback encoder (feature-hashed n-gram
 *    embeddings + domain term affinity) so instant client-side similarity scoring
 *    works offline even before an ONNX model binary is downloaded or in Expo Go.
 */

import AsyncStorage from '@react-native-async-storage/async-storage';
import { Paper } from '../types';

export interface MlpLayerWeights {
  in_features: number;
  out_features: number;
  activation: 'relu' | 'sigmoid';
  weight: number[][];
  bias: number[];
}

export interface EdgeClusterPrototype {
  cluster_id: number;
  label: string;
  keywords: string[];
  paper_count: number;
  centroid?: number[];
}

export interface EdgeUserProfile {
  schema_version: number;
  user_id: number;
  embedding_model: string;
  embedding_dim: number;
  total_trained: number;
  positive_count: number;
  negative_count: number;
  positive_centroid: number[] | null;
  negative_centroid: number[] | null;
  clusters: EdgeClusterPrototype[];
  positive_terms: Record<string, number>;
  negative_terms: Record<string, number>;
  mlp_layers: MlpLayerWeights[];
  updated_at: string;
}

export interface EdgeModelManifest {
  schema_version: number;
  runtime: string;
  fallback_runtime: string;
  embedding_model: {
    model_id: string;
    onnx_repo: string;
    onnx_url: string;
    vocab_url: string;
    embedding_dim: number;
    max_seq_length: number;
    pooling: string;
    quantization: string;
    approx_size_mb: number;
    inputs: string[];
    output: string;
  };
  preference_head: {
    format: string;
    profile_endpoint: string;
    onnx_endpoint: string | null;
  };
  generated_at: string;
}

export interface TokenizedSequence {
  inputIds: number[];
  attentionMask: number[];
  tokenTypeIds: number[];
}

export interface LocalScoreResult {
  score: number;
  backend: 'onnx' | 'local-fallback';
  matchedCluster?: string;
  latencyMs: number;
}

export interface EdgeInferenceStatus {
  enabled: boolean;
  onnxRuntimeAvailable: boolean;
  onnxSessionLoaded: boolean;
  hasSyncedProfile: boolean;
  profileUpdatedAt: string | null;
  totalTrained: number;
  embeddingDim: number;
  cachedEmbeddings: number;
}

interface OnnxSessionLike {
  run: (feeds: Record<string, any>) => Promise<Record<string, { data: Float32Array | number[]; dims?: number[] }>>;
  release?: () => Promise<void>;
}

interface OnnxRuntimeModuleLike {
  InferenceSession: {
    create: (uri: string) => Promise<OnnxSessionLike>;
  };
  Tensor: new (type: string, data: any, dims: number[]) => any;
}

const EDGE_SETTINGS_KEY = '@aura_edge_enabled';
const EDGE_PROFILE_PREFIX = '@aura_edge_profile:';

/**
 * Pure TypeScript WordPiece Tokenizer compatible with BERT / MiniLM vocab.txt.
 */
export class WordPieceTokenizer {
  private vocab: Map<string, number>;
  private readonly clsId: number;
  private readonly sepId: number;
  private readonly padId: number;
  private readonly unkId: number;

  constructor(vocabLines: string[]) {
    this.vocab = new Map();
    vocabLines.forEach((raw, idx) => {
      const token = raw.trim();
      if (token.length > 0) {
        this.vocab.set(token, idx);
      }
    });
    this.padId = this.vocab.get('[PAD]') ?? 0;
    this.unkId = this.vocab.get('[UNK]') ?? 100;
    this.clsId = this.vocab.get('[CLS]') ?? 101;
    this.sepId = this.vocab.get('[SEP]') ?? 102;
  }

  get vocabSize(): number {
    return this.vocab.size;
  }

  private basicSplit(text: string): string[] {
    return text
      .toLowerCase()
      .replace(/([^\w\s])/g, ' $1 ')
      .split(/\s+/)
      .filter(Boolean);
  }

  private wordPieceTokenizeWord(word: string): number[] {
    if (this.vocab.has(word)) {
      return [this.vocab.get(word)!];
    }
    if (word.length > 100) {
      return [this.unkId];
    }
    const subIds: number[] = [];
    let start = 0;
    while (start < word.length) {
      let end = word.length;
      let matchedId: number | undefined;
      while (start < end) {
        const substr = (start > 0 ? '##' : '') + word.slice(start, end);
        const id = this.vocab.get(substr);
        if (id !== undefined) {
          matchedId = id;
          break;
        }
        end -= 1;
      }
      if (matchedId === undefined) {
        return [this.unkId];
      }
      subIds.push(matchedId);
      start = end;
    }
    return subIds;
  }

  tokenize(text: string, maxLength: number = 128): TokenizedSequence {
    const words = this.basicSplit(text);
    const ids: number[] = [this.clsId];

    for (const word of words) {
      const pieces = this.wordPieceTokenizeWord(word);
      if (ids.length + pieces.length >= maxLength) {
        const remaining = maxLength - 1 - ids.length;
        if (remaining > 0) {
          ids.push(...pieces.slice(0, remaining));
        }
        break;
      }
      ids.push(...pieces);
    }
    ids.push(this.sepId);

    const attentionMask = new Array<number>(ids.length).fill(1);
    while (ids.length < maxLength) {
      ids.push(this.padId);
      attentionMask.push(0);
    }
    const tokenTypeIds = new Array<number>(maxLength).fill(0);

    return {
      inputIds: ids.slice(0, maxLength),
      attentionMask: attentionMask.slice(0, maxLength),
      tokenTypeIds,
    };
  }
}

/**
 * L2-normalise a float vector in place or return a new normalised copy.
 */
export function l2Normalise(vec: Float32Array | number[]): Float32Array {
  const out = vec instanceof Float32Array ? new Float32Array(vec) : Float32Array.from(vec);
  let sumSq = 0;
  for (let i = 0; i < out.length; i += 1) {
    sumSq += out[i] * out[i];
  }
  const norm = Math.sqrt(sumSq);
  if (norm > 1e-8) {
    for (let i = 0; i < out.length; i += 1) {
      out[i] /= norm;
    }
  }
  return out;
}

/**
 * Cosine similarity between two equal-length vectors.
 */
export function cosineSimilarity(a: Float32Array | number[], b: Float32Array | number[]): number {
  const len = Math.min(a.length, b.length);
  if (len === 0) return 0;
  let dot = 0;
  let normA = 0;
  let normB = 0;
  for (let i = 0; i < len; i += 1) {
    const av = a[i];
    const bv = b[i];
    dot += av * bv;
    normA += av * av;
    normB += bv * bv;
  }
  const denom = Math.sqrt(normA) * Math.sqrt(normB);
  if (denom <= 1e-8) return 0;
  return dot / denom;
}

/**
 * Attention-masked mean pooling over token embeddings [seqLen, hiddenDim] -> L2-normalised [hiddenDim].
 */
export function meanPoolAndNormalise(
  hiddenState: Float32Array | number[],
  attentionMask: number[],
  hiddenDim: number
): Float32Array {
  const pooled = new Float32Array(hiddenDim);
  let activeTokens = 0;
  const seqLen = Math.min(attentionMask.length, Math.floor(hiddenState.length / hiddenDim));
  for (let t = 0; t < seqLen; t += 1) {
    if (attentionMask[t] <= 0) continue;
    activeTokens += 1;
    const base = t * hiddenDim;
    for (let d = 0; d < hiddenDim; d += 1) {
      pooled[d] += hiddenState[base + d];
    }
  }
  if (activeTokens > 0) {
    for (let d = 0; d < hiddenDim; d += 1) {
      pooled[d] /= activeTokens;
    }
  }
  return l2Normalise(pooled);
}

/**
 * Execute exported PaperPreferenceNet MLP layers (Linear + ReLU ... + Sigmoid) on-device.
 */
export function runPreferenceMlp(
  embedding: Float32Array | number[],
  layers: MlpLayerWeights[]
): number {
  if (!layers || layers.length === 0) return 0.5;
  let current: number[] = Array.from(embedding);

  for (const layer of layers) {
    if (current.length !== layer.in_features) {
      return 0.5;
    }
    const next = new Array<number>(layer.out_features);
    for (let o = 0; o < layer.out_features; o += 1) {
      const row = layer.weight[o];
      let acc = layer.bias[o] ?? 0;
      for (let i = 0; i < layer.in_features; i += 1) {
        acc += row[i] * current[i];
      }
      if (layer.activation === 'relu') {
        next[o] = acc > 0 ? acc : 0;
      } else if (layer.activation === 'sigmoid') {
        next[o] = 1 / (1 + Math.exp(-Math.max(-30, Math.min(30, acc))));
      } else {
        next[o] = acc;
      }
    }
    current = next;
  }

  return current.length > 0 ? Math.max(0, Math.min(1, current[0])) : 0.5;
}

/**
 * Deterministic signed feature-hashing encoder (unigrams + bigrams) into L2-normalised dim space.
 * Used as a zero-dependency instant offline embedding fallback when ONNX Runtime is unavailable.
 */
export function encodeTextHashEmbedding(text: string, dim: number = 384): Float32Array {
  const vec = new Float32Array(dim);
  const tokens = (text || '')
    .toLowerCase()
    .replace(/[^a-z0-9_\s-]/g, ' ')
    .split(/\s+/)
    .filter(tok => tok.length >= 2);

  if (tokens.length === 0) return vec;

  const features: string[] = [...tokens];
  for (let i = 0; i + 1 < tokens.length; i += 1) {
    features.push(`${tokens[i]}_${tokens[i + 1]}`);
  }

  for (const feat of features) {
    // FNV-1a 32-bit hash for bucket + sign bit
    let h = 2166136261;
    for (let i = 0; i < feat.length; i += 1) {
      h ^= feat.charCodeAt(i);
      h = Math.imul(h, 16777619);
    }
    const bucket = (h >>> 1) % dim;
    const sign = (h & 1) === 0 ? 1.0 : -1.0;
    vec[bucket] += sign;
  }

  return l2Normalise(vec);
}

/**
 * Attempt to resolve optional `onnxruntime-react-native` without breaking Jest / Expo Go bundlers.
 */
function tryLoadOnnxRuntime(): OnnxRuntimeModuleLike | null {
  try {
    // Dynamic require avoids Metro static bundle failures when native ONNX binary is absent.
    const moduleName = 'onnxruntime-react-native';
    // eslint-disable-next-line @typescript-eslint/no-var-requires
    const ort = (global as any).__AURA_ONNX_RUNTIME__ ?? require(moduleName);
    if (ort && ort.InferenceSession && ort.Tensor) {
      return ort as OnnxRuntimeModuleLike;
    }
  } catch {
    // Expected in Expo Go / web / Jest unless injected for testing
  }
  return null;
}

export class EdgeInferenceService {
  private enabled: boolean = true;
  private profile: EdgeUserProfile | null = null;
  private session: OnnxSessionLike | null = null;
  private tokenizer: WordPieceTokenizer | null = null;
  private ort: OnnxRuntimeModuleLike | null = null;
  private embeddingCache: Map<string, { vector: Float32Array; backend: 'onnx' | 'local-fallback' }> = new Map();
  private maxSeqLength: number = 128;
  private embeddingDim: number = 384;

  async initialise(scope: string = 'default'): Promise<void> {
    this.ort = tryLoadOnnxRuntime();
    try {
      const enabledRaw = await AsyncStorage.getItem(EDGE_SETTINGS_KEY);
      if (enabledRaw !== null) {
        this.enabled = enabledRaw === 'true';
      }
      const profileRaw = await AsyncStorage.getItem(`${EDGE_PROFILE_PREFIX}${scope}`);
      if (profileRaw) {
        this.profile = JSON.parse(profileRaw) as EdgeUserProfile;
        if (this.profile.embedding_dim) {
          this.embeddingDim = this.profile.embedding_dim;
        }
      }
    } catch {
      // Ignore storage read errors and fall back to defaults
    }
  }

  async setEnabled(value: boolean): Promise<void> {
    this.enabled = value;
    try {
      await AsyncStorage.setItem(EDGE_SETTINGS_KEY, value ? 'true' : 'false');
    } catch {
      // Ignore storage write errors
    }
  }

  isEnabled(): boolean {
    return this.enabled;
  }

  async saveProfile(profile: EdgeUserProfile, scope: string = 'default'): Promise<void> {
    this.profile = profile;
    this.embeddingDim = profile.embedding_dim || 384;
    try {
      await AsyncStorage.setItem(`${EDGE_PROFILE_PREFIX}${scope}`, JSON.stringify(profile));
    } catch {
      // Ignore storage write errors
    }
  }

  getProfile(): EdgeUserProfile | null {
    return this.profile;
  }

  /**
   * Load a local quantized ONNX MiniLM model and its WordPiece vocabulary.
   */
  async loadOnnxModel(modelUri: string, vocabLines: string[], maxSeqLength: number = 128): Promise<boolean> {
    this.ort = this.ort ?? tryLoadOnnxRuntime();
    if (!this.ort) {
      return false;
    }
    this.tokenizer = new WordPieceTokenizer(vocabLines);
    this.maxSeqLength = maxSeqLength;
    this.session = await this.ort.InferenceSession.create(modelUri);
    this.embeddingCache.clear();
    return true;
  }

  /**
   * Compute an L2-normalised paper embedding using ONNX Runtime when loaded, or deterministic fallback.
   */
  async embedPaper(paper: Pick<Paper, 'arxiv_id' | 'title' | 'abstract'>): Promise<{
    vector: Float32Array;
    backend: 'onnx' | 'local-fallback';
  }> {
    const cacheKey = `${paper.arxiv_id}:${paper.title?.length ?? 0}`;
    const cached = this.embeddingCache.get(cacheKey);
    if (cached) return cached;

    const text = `${paper.title || ''}. ${paper.abstract || ''}`;

    if (this.session && this.tokenizer && this.ort) {
      const seq = this.tokenizer.tokenize(text, this.maxSeqLength);
      const makeInt64 = (vals: number[]) =>
        typeof BigInt64Array !== 'undefined' ? BigInt64Array.from(vals.map(v => BigInt(v))) : Int32Array.from(vals);
      const tensorType = typeof BigInt64Array !== 'undefined' ? 'int64' : 'int32';

      const feeds: Record<string, any> = {
        input_ids: new this.ort.Tensor(tensorType, makeInt64(seq.inputIds), [1, this.maxSeqLength]),
        attention_mask: new this.ort.Tensor(tensorType, makeInt64(seq.attentionMask), [1, this.maxSeqLength]),
        token_type_ids: new this.ort.Tensor(tensorType, makeInt64(seq.tokenTypeIds), [1, this.maxSeqLength]),
      };

      const outputs = await this.session.run(feeds);
      const firstKey = Object.keys(outputs)[0];
      const hidden = outputs[firstKey]?.data ?? new Float32Array(this.embeddingDim);
      const vector = meanPoolAndNormalise(hidden, seq.attentionMask, this.embeddingDim);
      const result = { vector, backend: 'onnx' as const };
      this.embeddingCache.set(cacheKey, result);
      return result;
    }

    const vector = encodeTextHashEmbedding(text, this.embeddingDim);
    const result = { vector, backend: 'local-fallback' as const };
    this.embeddingCache.set(cacheKey, result);
    return result;
  }

  /**
   * Score a paper completely on-device without any network call.
   */
  async scorePaperLocally(paper: Pick<Paper, 'arxiv_id' | 'title' | 'abstract'>): Promise<LocalScoreResult> {
    const start = Date.now();
    const { vector, backend } = await this.embedPaper(paper);
    const profile = this.profile;

    if (!profile) {
      return { score: 0.5, backend, latencyMs: Date.now() - start };
    }

    let score = 0.5;
    let matchedCluster: string | undefined;

    if (backend === 'onnx') {
      // Full neural inference path using exact PaperPreferenceNet MLP + prototype centroids
      const mlpScore = profile.mlp_layers?.length
        ? runPreferenceMlp(vector, profile.mlp_layers)
        : null;

      let centroidScore: number | null = null;
      if (profile.positive_centroid) {
        const posSim = cosineSimilarity(vector, profile.positive_centroid);
        const negSim = profile.negative_centroid ? cosineSimilarity(vector, profile.negative_centroid) : 0;
        centroidScore = Math.max(0, Math.min(1, 0.5 + 0.5 * (posSim - 0.5 * negSim)));
      }

      if (mlpScore !== null && centroidScore !== null) {
        score = 0.7 * mlpScore + 0.3 * centroidScore;
      } else if (mlpScore !== null) {
        score = mlpScore;
      } else if (centroidScore !== null) {
        score = centroidScore;
      }

      // Match nearest interest prototype cluster
      let bestClusterSim = 0.25;
      for (const c of profile.clusters || []) {
        if (!c.centroid) continue;
        const sim = cosineSimilarity(vector, c.centroid);
        if (sim > bestClusterSim) {
          bestClusterSim = sim;
          matchedCluster = c.label;
        }
      }
    } else {
      // Instant lexical + domain-term + cluster keyword scoring when ONNX binary isn't loaded
      const text = `${paper.title || ''} ${paper.abstract || ''}`.toLowerCase();
      const tokens = new Set(text.replace(/[^a-z0-9_\s-]/g, ' ').split(/\s+/).filter(Boolean));
      let posHit = 0;
      let posTotal = 0;
      for (const [term, w] of Object.entries(profile.positive_terms || {})) {
        posTotal += w;
        if (tokens.has(term)) posHit += w;
      }
      let negHit = 0;
      let negTotal = 0;
      for (const [term, w] of Object.entries(profile.negative_terms || {})) {
        negTotal += w;
        if (tokens.has(term)) negHit += w;
      }
      const posRatio = posTotal > 0 ? Math.min(1, (posHit / posTotal) * 3.5) : 0;
      const negRatio = negTotal > 0 ? Math.min(1, (negHit / negTotal) * 3.0) : 0;
      score = Math.max(0.05, Math.min(0.98, 0.45 + 0.5 * posRatio - 0.35 * negRatio));

      let bestKwHits = 0;
      for (const c of profile.clusters || []) {
        const hits = (c.keywords || []).filter(kw => text.includes(kw.toLowerCase())).length;
        if (hits > bestKwHits) {
          bestKwHits = hits;
          matchedCluster = c.label;
        }
      }
    }

    return {
      score: Math.round(score * 1000) / 1000,
      backend,
      matchedCluster,
      latencyMs: Math.max(0, Date.now() - start),
    };
  }

  /**
   * Compute client-side semantic similarity between a target paper and candidate papers.
   */
  async findSimilarLocally(
    target: Paper,
    candidates: Paper[],
    limit: number = 5
  ): Promise<Array<Paper & { local_similarity: number; local_backend: 'onnx' | 'local-fallback' }>> {
    const targetEmb = await this.embedPaper(target);
    const scored: Array<Paper & { local_similarity: number; local_backend: 'onnx' | 'local-fallback' }> = [];

    for (const cand of candidates) {
      if (cand.arxiv_id === target.arxiv_id) continue;
      const candEmb = await this.embedPaper(cand);
      const sim = cosineSimilarity(targetEmb.vector, candEmb.vector);
      scored.push({
        ...cand,
        local_similarity: Math.round(sim * 1000) / 1000,
        local_backend: targetEmb.backend,
      });
    }

    scored.sort((a, b) => b.local_similarity - a.local_similarity);
    return scored.slice(0, limit);
  }

  /**
   * Score and rank a batch of papers locally on-device with zero network round-trips.
   */
  async rankPapersLocally(
    papers: Paper[]
  ): Promise<Array<Paper & { local_score: number; local_backend: 'onnx' | 'local-fallback'; local_cluster?: string }>> {
    const out: Array<Paper & { local_score: number; local_backend: 'onnx' | 'local-fallback'; local_cluster?: string }> = [];
    for (const p of papers) {
      const res = await this.scorePaperLocally(p);
      out.push({
        ...p,
        local_score: res.score,
        local_backend: res.backend,
        local_cluster: res.matchedCluster,
      });
    }
    out.sort((a, b) => b.local_score - a.local_score);
    return out;
  }

  /**
   * Synchronise the user's compact preference profile & optional ONNX manifest from the server.
   */
  async syncFromServer(
    fetchProfile: () => Promise<EdgeUserProfile>,
    scope: string = 'default',
    fetchManifest?: () => Promise<EdgeModelManifest>
  ): Promise<{ profile: EdgeUserProfile; manifest?: EdgeModelManifest }> {
    const profile = await fetchProfile();
    await this.saveProfile(profile, scope);
    let manifest: EdgeModelManifest | undefined;
    if (fetchManifest) {
      try {
        manifest = await fetchManifest();
      } catch {
        // Manifest fetch is optional; profile alone powers local scoring
      }
    }
    return { profile, manifest };
  }

  getStatus(): EdgeInferenceStatus {
    return {
      enabled: this.enabled,
      onnxRuntimeAvailable: this.ort !== null,
      onnxSessionLoaded: this.session !== null,
      hasSyncedProfile: this.profile !== null,
      profileUpdatedAt: this.profile?.updated_at ?? null,
      totalTrained: this.profile?.total_trained ?? 0,
      embeddingDim: this.embeddingDim,
      cachedEmbeddings: this.embeddingCache.size,
    };
  }

  clearCache(): void {
    this.embeddingCache.clear();
  }
}

export const edgeInference = new EdgeInferenceService();
