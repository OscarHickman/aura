export interface Paper {
  arxiv_id: string;
  title: string;
  abstract: string;
  authors: string[];
  categories: string[];
  score?: number;
  model_score?: number;
  freshness_bonus?: number;
  summary_bonus?: number;
  url?: string;
  pdf_url?: string;
  summary?: string;
  deep_summary?: string;
  published?: string;
  updated?: string;
  comments?: string;
  rating?: number | null;
  tags?: string[];
  collections?: { id: number; name: string }[];
  notes?: Note[];
  in_reading_list?: boolean;
  from_followed_author?: boolean;
  from_collaborator?: boolean;
  cites_user_work?: boolean;
  citation_count?: number;
  similar_papers?: Paper[];
}

export interface Note {
  id: number;
  pending?: boolean;
  client_mutation_id?: string;
  content: string;
  arxiv_id?: string;
  note_type?: string;
  created_at: string;
  updated_at?: string;
}

export interface MyPaper {
  id: number;
  title: string;
  arxiv_id?: string;
  doi?: string;
  citation_count: number;
  created_at: string;
}

export interface Collection {
  id: number;
  name: string;
  description?: string;
  paper_count?: number;
  is_public?: boolean;
}

export interface CitationEvent {
  id: number;
  my_paper_id: number;
  my_paper_title: string;
  citing_arxiv_id: string;
  citing_title?: string;
  citing_authors?: string;
  detected_at: string;
  notified: number;
}

export interface User {
  id: number;
  email: string;
  is_admin: boolean;
}

export interface AuthState {
  serverUrl: string;
  token: string | null;
  user: User | null;
  isLoading: boolean;
  error: string | null;
}

export interface PapersResponse {
  papers: Paper[];
  page: number;
  per_page: number;
  has_more?: boolean;
  total: number;
  filter: string;
}

export interface ResearchBrief {
  date: string;
  content: string;
  created_at?: string;
}

export interface VelocityAlert {
  id: number;
  tag: string;
  previous_weekly_rate: number;
  current_rate: number;
  spike_factor: number;
  detected_at: string;
}

export interface TrendsData {
  trends?: Record<string, any>;
  alerts?: VelocityAlert[];
  upcoming_events?: Array<{ id: number; name: string; date: string; type: string; notes?: string }>;
}

export interface DeepSummaryResponse {
  arxiv_id: string;
  mode: 'grad_student' | 'expert';
  summary: string;
}

export interface DevicePushToken {
  id: number;
  user_id: number;
  device_token: string;
  platform: string;
  device_name?: string;
  created_at: string;
  last_used_at: string;
}

export interface CosmologicalConstraint {
  parameter: string;
  label: string;
  symbol: string;
  unit: string;
  value: number;
  error_plus: number;
  error_minus: number;
  upper_limit: boolean;
  latex: string;
  context?: string;
  planck_tension_sigma: number | null;
  desi_tension_sigma: number | null;
  planck_status: string;
  desi_status: string;
  plot_range: [number, number];
}

export interface ExtractedEquation {
  environment: string;
  label?: string | null;
  latex: string;
  is_cosmological: boolean;
  relevance_score: number;
}

export interface ExtractedFigure {
  index: number;
  label: string;
  source_path: string;
  caption: string;
  is_contour: boolean;
  asset_filename?: string | null;
  format?: string;
}

export interface ContourEllipseSpec {
  name: string;
  color: string;
  x: number;
  y: number;
  sx: number;
  sy: number;
  rho: number;
}

export interface ContourPlane2D {
  id: string;
  title: string;
  x_param: string;
  y_param: string;
  x_label: string;
  y_label: string;
  x_range: [number, number];
  y_range: [number, number];
  paper: ContourEllipseSpec;
  references: ContourEllipseSpec[];
}

export interface PaperMultimodalData {
  arxiv_id: string;
  source_type: string;
  equations: ExtractedEquation[];
  figures: ExtractedFigure[];
  constraints: CosmologicalConstraint[];
  contour_planes?: ContourPlane2D[];
  cached?: boolean;
}

export interface ResearchGroup {
  id: number;
  name: string;
  description?: string | null;
  role?: string;
  weight?: number;
  created_at?: string;
}

export interface GroupConsensusPaper extends Paper {
  consensus_score: number;
  consensus_percent: number;
  weighted_rating: number;
  rater_count: number;
  agreement_ratio: number;
  supervisor_endorsed: boolean;
  consensus_badge: string;
  raters: Array<{
    user_id: number;
    email: string;
    role: string;
    weight: number;
    rating: number;
  }>;
}

export interface JournalClubPack {
  id: number;
  group_id?: number | null;
  title: string;
  week_label: string;
  paper_ids: string[];
  papers_count?: number;
  slide_count?: number;
  markdown_content?: string;
  pdf_url?: string;
  markdown_url?: string;
  created_at?: string;
}

