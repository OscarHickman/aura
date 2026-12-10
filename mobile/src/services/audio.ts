import {
  createAudioPlayer,
  setAudioModeAsync,
  type AudioPlayer,
  type AudioStatus,
} from 'expo-audio';

export interface AudioPlaybackState {
  isLoaded: boolean;
  isPlaying: boolean;
  positionMillis: number;
  durationMillis: number;
  rate: number;
  error?: string;
}

type AudioStateListener = (state: AudioPlaybackState) => void;
type StatusSubscription = { remove: () => void };

class AudioBriefingService {
  private player: AudioPlayer | null = null;
  private statusSubscription: StatusSubscription | null = null;
  private currentUrl: string | null = null;
  private listeners: Set<AudioStateListener> = new Set();
  private state: AudioPlaybackState = {
    isLoaded: false,
    isPlaying: false,
    positionMillis: 0,
    durationMillis: 0,
    rate: 1.0,
  };

  subscribe(listener: AudioStateListener): () => void {
    this.listeners.add(listener);
    listener(this.state);
    return () => {
      this.listeners.delete(listener);
    };
  }

  private updateState(newState: Partial<AudioPlaybackState>) {
    this.state = { ...this.state, ...newState };
    this.listeners.forEach((listener) => listener(this.state));
  }

  private onPlaybackStatusUpdate = (status: AudioStatus) => {
    if (status.error) {
      this.updateState({ isLoaded: false, isPlaying: false, error: status.error });
      return;
    }

    if (!status.isLoaded) {
      this.updateState({ isLoaded: false, isPlaying: false });
      return;
    }

    this.updateState({
      isLoaded: true,
      isPlaying: status.playing,
      positionMillis: Math.round((status.currentTime || 0) * 1000),
      durationMillis: Math.round((status.duration || 0) * 1000),
      rate: status.playbackRate || this.state.rate,
      error: undefined,
    });
  };

  async loadAudio(url: string): Promise<boolean> {
    if (this.currentUrl === url && this.player) {
      return true;
    }

    try {
      if (this.player) {
        this.statusSubscription?.remove();
        this.statusSubscription = null;
        this.player.pause();
        this.player.remove();
        this.player = null;
      }

      await setAudioModeAsync({
        playsInSilentMode: true,
        shouldPlayInBackground: true,
        interruptionMode: 'duckOthers',
      });

      const player = createAudioPlayer({ uri: url }, { updateInterval: 500 });
      player.shouldCorrectPitch = true;
      player.setPlaybackRate(this.state.rate);
      this.statusSubscription = player.addListener(
        'playbackStatusUpdate',
        this.onPlaybackStatusUpdate
      );

      this.player = player;
      this.currentUrl = url;
      this.updateState({
        isLoaded: true,
        isPlaying: false,
        positionMillis: 0,
        error: undefined,
      });
      return true;
    } catch (e: unknown) {
      const message = e instanceof Error ? e.message : 'Failed to load audio';
      this.updateState({ error: message });
      return false;
    }
  }

  async play(): Promise<void> {
    if (this.player) {
      this.player.play();
      this.updateState({ isPlaying: true });
    }
  }

  async pause(): Promise<void> {
    if (this.player) {
      this.player.pause();
      this.updateState({ isPlaying: false });
    }
  }

  async togglePlayPause(): Promise<void> {
    if (this.state.isPlaying) {
      await this.pause();
    } else {
      await this.play();
    }
  }

  async seek(positionMillis: number): Promise<void> {
    if (this.player) {
      const clampedMillis = Math.max(0, positionMillis);
      await this.player.seekTo(clampedMillis / 1000);
      this.updateState({ positionMillis: clampedMillis });
    }
  }

  async skip(deltaMillis: number): Promise<void> {
    if (this.player && this.state.isLoaded) {
      const target = Math.max(
        0,
        Math.min(this.state.durationMillis, this.state.positionMillis + deltaMillis)
      );
      await this.seek(target);
    }
  }

  async setRate(rate: number): Promise<void> {
    if (this.player) {
      this.player.shouldCorrectPitch = true;
      this.player.setPlaybackRate(rate);
      this.updateState({ rate });
    }
  }

  async stopAndUnload(): Promise<void> {
    if (this.player) {
      this.player.pause();
      this.statusSubscription?.remove();
      this.statusSubscription = null;
      this.player.remove();
      this.player = null;
      this.currentUrl = null;
      this.updateState({ isLoaded: false, isPlaying: false, positionMillis: 0 });
    }
  }
}

export const audioBriefingService = new AudioBriefingService();
