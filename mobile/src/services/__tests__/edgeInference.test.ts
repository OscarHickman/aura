import AsyncStorage from '@react-native-async-storage/async-storage';
import {
  WordPieceTokenizer,
  cosineSimilarity,
  l2Normalise,
  meanPoolAndNormalise,
  runPreferenceMlp,
  encodeTextHashEmbedding,
  EdgeInferenceService,
  EdgeUserProfile,
} from '../edgeInference';
import { api } from '../../api/client';

const { buildExportOptionsPlist } = require('../../../scripts/generate-ios-export-options');

describe('On-Device Edge Embedding Inference (ONNX + Local Fallback)', () => {
  beforeEach(async () => {
    await AsyncStorage.clear();
    delete (global as any).__AURA_ONNX_RUNTIME__;
  });

  test('WordPieceTokenizer produces CLS/SEP/PAD tokens and greedy subwords', () => {
    const vocab = ['[PAD]', '[UNK]', '[CLS]', '[SEP]', 'galaxy', 'cluster', '##ing', 'sbi', '.'];
    const tokenizer = new WordPieceTokenizer(vocab);
    const seq = tokenizer.tokenize('Galaxy clustering SBI.', 8);

    expect(seq.inputIds).toEqual([2, 4, 5, 6, 7, 8, 3, 0]);
    expect(seq.attentionMask).toEqual([1, 1, 1, 1, 1, 1, 1, 0]);
    expect(seq.tokenTypeIds).toEqual([0, 0, 0, 0, 0, 0, 0, 0]);
  });

  test('meanPoolAndNormalise averages active tokens and L2-normalises', () => {
    // 3 tokens, hiddenDim = 2; third token masked out
    const hidden = new Float32Array([3, 0, 3, 8, 999, 999]);
    const mask = [1, 1, 0];
    const pooled = meanPoolAndNormalise(hidden, mask, 2);
    // Mean of [3, 0] and [3, 8] is [3, 4], L2 norm = 5 => [0.6, 0.8]
    expect(pooled[0]).toBeCloseTo(0.6, 5);
    expect(pooled[1]).toBeCloseTo(0.8, 5);
  });

  test('runPreferenceMlp computes exact ReLU + Sigmoid forward pass', () => {
    const layers = [
      {
        in_features: 2,
        out_features: 2,
        activation: 'relu' as const,
        weight: [
          [1, 0],
          [0, -1],
        ],
        bias: [0.5, 0.0],
      },
      {
        in_features: 2,
        out_features: 1,
        activation: 'sigmoid' as const,
        weight: [[2.0, 1.0]],
        bias: [-1.0],
      },
    ];
    // Input [1.0, 2.0] -> Layer1: [1.5, -2.0] -> ReLU: [1.5, 0.0] -> Layer2: 2*1.5 - 1 = 2.0 -> sigmoid(2.0)
    const score = runPreferenceMlp([1.0, 2.0], layers);
    const expected = 1 / (1 + Math.exp(-2.0));
    expect(score).toBeCloseTo(expected, 5);
  });

  test('EdgeInferenceService scores papers using injected ONNX Runtime session', async () => {
    const mockRun = jest.fn().mockResolvedValue({
      last_hidden_state: {
        // 4 tokens x 4 dims -> constant [1, 0, 0, 0]
        data: new Float32Array([1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 0, 0, 0, 0]),
      },
    });
    const mockCreate = jest.fn().mockResolvedValue({ run: mockRun });
    class MockTensor {
      type: string;
      data: any;
      dims: number[];
      constructor(type: string, data: any, dims: number[]) {
        this.type = type;
        this.data = data;
        this.dims = dims;
      }
    }
    (global as any).__AURA_ONNX_RUNTIME__ = {
      InferenceSession: { create: mockCreate },
      Tensor: MockTensor,
    };

    const service = new EdgeInferenceService();
    const profile: EdgeUserProfile = {
      schema_version: 1,
      user_id: 1,
      embedding_model: 'all-MiniLM-L6-v2',
      embedding_dim: 4,
      total_trained: 10,
      positive_count: 6,
      negative_count: 4,
      positive_centroid: [1, 0, 0, 0],
      negative_centroid: [0, 1, 0, 0],
      clusters: [{ cluster_id: 0, label: 'SBI & Clustering', keywords: ['sbi'], paper_count: 5, centroid: [1, 0, 0, 0] }],
      positive_terms: { sbi: 1.0 },
      negative_terms: {},
      mlp_layers: [
        {
          in_features: 4,
          out_features: 1,
          activation: 'sigmoid',
          weight: [[3.0, -2.0, 0, 0]],
          bias: [0.0],
        },
      ],
      updated_at: '2026-10-18T00:00:00Z',
    };

    await service.saveProfile(profile, 'test');
    const loaded = await service.loadOnnxModel('file:///minilm.onnx', ['[PAD]', '[UNK]', '[CLS]', '[SEP]', 'sbi'], 4);
    expect(loaded).toBe(true);

    const res = await service.scorePaperLocally({
      arxiv_id: '2601.00001',
      title: 'SBI galaxy clustering',
      abstract: 'Neural posterior inference.',
    });
    expect(res.backend).toBe('onnx');
    expect(res.score).toBeGreaterThan(0.9);
    expect(res.matchedCluster).toBe('SBI & Clustering');
    expect(mockRun).toHaveBeenCalledTimes(1);
    expect(service.getStatus().onnxSessionLoaded).toBe(true);
  });

  test('EdgeInferenceService local fallback ranks similar papers offline', async () => {
    const service = new EdgeInferenceService();
    const profile: EdgeUserProfile = {
      schema_version: 1,
      user_id: 1,
      embedding_model: 'all-MiniLM-L6-v2',
      embedding_dim: 64,
      total_trained: 5,
      positive_count: 4,
      negative_count: 1,
      positive_centroid: null,
      negative_centroid: null,
      clusters: [{ cluster_id: 0, label: 'SBI & GALFORM', keywords: ['galform', 'sbi'], paper_count: 4 }],
      positive_terms: { galform: 1.0, clustering: 0.9, sbi: 1.0 },
      negative_terms: { exoplanet: 1.0 },
      mlp_layers: [],
      updated_at: '2026-10-18T00:00:00Z',
    };
    await service.saveProfile(profile, 'offline-scope');

    const target = {
      arxiv_id: '2601.1',
      title: 'GALFORM SBI Galaxy Clustering',
      abstract: 'Simulation-based inference for galaxy clustering in DESI.',
      authors: ['Oscar Hickman'],
      categories: ['astro-ph.CO'],
    };
    const similar = {
      arxiv_id: '2601.2',
      title: 'Galaxy Clustering with GALFORM and DESI',
      abstract: 'Small-scale galaxy clustering mocks for SBI.',
      authors: ['Carlton Baugh'],
      categories: ['astro-ph.CO'],
    };
    const unrelated = {
      arxiv_id: '2601.3',
      title: 'Exoplanet Atmosphere Spectroscopy',
      abstract: 'Transit spectra of hot Jupiters.',
      authors: ['Jane Doe'],
      categories: ['astro-ph.EP'],
    };

    const scoreGood = await service.scorePaperLocally(target);
    const scoreBad = await service.scorePaperLocally(unrelated);
    expect(scoreGood.backend).toBe('local-fallback');
    expect(scoreGood.score).toBeGreaterThan(scoreBad.score);
    expect(scoreGood.matchedCluster).toBe('SBI & GALFORM');

    const neighbours = await service.findSimilarLocally(target, [unrelated, similar], 2);
    expect(neighbours[0].arxiv_id).toBe('2601.2');
    expect(neighbours[0].local_similarity).toBeGreaterThan(neighbours[1].local_similarity);

    // Sanity check hash helper & cosine helper
    const h = encodeTextHashEmbedding('cosmology desi', 32);
    expect(cosineSimilarity(h, l2Normalise(h))).toBeCloseTo(1.0, 5);
  });

  test('iOS ExportOptions.plist generator produces valid App Store Connect plist', () => {
    const plist = buildExportOptionsPlist({
      bundleId: 'com.oscarhickman.aura',
      teamId: 'ABCDE12345',
      profileName: 'AURA AppStore Profile',
    });
    expect(plist).toContain('<string>app-store-connect</string>');
    expect(plist).toContain('<string>ABCDE12345</string>');
    expect(plist).toContain('<key>com.oscarhickman.aura</key>');
    expect(plist).toContain('<string>AURA AppStore Profile</string>');
    expect(() => buildExportOptionsPlist({ teamId: '', profileName: 'x' })).toThrow();
  });

  test('AuraApiClient exposes multimodal, edge, group consensus, and journal club endpoints', async () => {
    const spy = jest.spyOn(api as any, 'request').mockResolvedValue({ ok: true });
    await api.getPaperMultimodal('2601.10001', true);
    expect(spy).toHaveBeenLastCalledWith('/api/papers/2601.10001/multimodal?refresh=true');

    await api.extractPaperMultimodal('2601.10001', false);
    expect(spy).toHaveBeenLastCalledWith('/api/papers/2601.10001/multimodal', {
      method: 'POST',
      body: JSON.stringify({ allow_network: false }),
    });

    await api.getEdgeModelManifest();
    expect(spy).toHaveBeenLastCalledWith('/api/edge/model-manifest');

    await api.getEdgeUserProfile(true);
    expect(spy).toHaveBeenLastCalledWith('/api/edge/profile');

    await api.getGroups();
    expect(spy).toHaveBeenLastCalledWith('/api/groups');

    await api.getGroupConsensus(3, 'supervisor_picks', 25);
    expect(spy).toHaveBeenLastCalledWith('/api/groups/3/consensus?sort=supervisor_picks&limit=25');

    await api.generateJournalClubPack(3, { title: 'Weekly Deck', limit: 4 });
    expect(spy).toHaveBeenLastCalledWith('/api/groups/3/journal-club', {
      method: 'POST',
      body: JSON.stringify({ title: 'Weekly Deck', limit: 4 }),
    });
    spy.mockRestore();
  });

  test('rankPapersLocally and syncFromServer work end-to-end offline', async () => {
    const service = new EdgeInferenceService();
    const mockProfile: EdgeUserProfile = {
      schema_version: 1,
      user_id: 1,
      embedding_model: 'all-MiniLM-L6-v2',
      embedding_dim: 32,
      total_trained: 8,
      positive_count: 6,
      negative_count: 2,
      positive_centroid: null,
      negative_centroid: null,
      clusters: [{ cluster_id: 0, label: 'SBI', keywords: ['sbi', 'desi'], paper_count: 6 }],
      positive_terms: { sbi: 1.0, desi: 1.0, clustering: 0.8 },
      negative_terms: { pulsar: 1.0 },
      mlp_layers: [],
      updated_at: '2026-10-18T00:00:00Z',
    };
    const synced = await service.syncFromServer(async () => mockProfile, 'unit-scope');
    expect(synced.profile.total_trained).toBe(8);

    const ranked = await service.rankPapersLocally([
      {
        arxiv_id: '2601.a',
        title: 'Pulsar Timing Noise',
        abstract: 'Radio pulsar timing arrays.',
        authors: ['A'],
        categories: ['astro-ph.HE'],
      },
      {
        arxiv_id: '2601.b',
        title: 'SBI for DESI Galaxy Clustering',
        abstract: 'Simulation-based inference on DESI clustering.',
        authors: ['B'],
        categories: ['astro-ph.CO'],
      },
    ]);
    expect(ranked[0].arxiv_id).toBe('2601.b');
    expect(ranked[0].local_score).toBeGreaterThan(ranked[1].local_score);
  });

  test('withHomeServer Expo config plugin configures Android cleartext and iOS ATS Info.plist', () => {
    const withHomeServer = require('../../../plugins/withHomeServer');
    const baseConfig: any = {
      name: 'AURA',
      slug: 'aura-mobile',
      modResults: {},
    };
    const result = withHomeServer(baseConfig);
    expect(result.mods).toBeDefined();
    expect(result.mods.android).toBeDefined();
    expect(result.mods.ios).toBeDefined();
    expect(typeof result.mods.ios.infoPlist).toBe('function');
  });
});
