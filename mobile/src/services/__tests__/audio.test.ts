import { createAudioPlayer, setAudioModeAsync } from 'expo-audio';
import { audioBriefingService, type AudioPlaybackState } from '../audio';

type StatusCallback = (status: {
  isLoaded: boolean;
  playing: boolean;
  currentTime: number;
  duration: number;
  playbackRate: number;
  error: string | null;
}) => void;

const mockRemoveListener = jest.fn();
let capturedStatusListener: StatusCallback | null = null;

const createMockPlayer = () => ({
  play: jest.fn(),
  pause: jest.fn(),
  remove: jest.fn(),
  seekTo: jest.fn().mockResolvedValue(undefined),
  setPlaybackRate: jest.fn(),
  shouldCorrectPitch: false,
  addListener: jest.fn((_event: string, listener: StatusCallback) => {
    capturedStatusListener = listener;
    return { remove: mockRemoveListener };
  }),
});

jest.mock('expo-audio', () => ({
  createAudioPlayer: jest.fn(),
  setAudioModeAsync: jest.fn().mockResolvedValue(undefined),
}));

describe('audioBriefingService (expo-audio)', () => {
  let mockPlayer: ReturnType<typeof createMockPlayer>;

  beforeEach(async () => {
    jest.clearAllMocks();
    capturedStatusListener = null;
    await audioBriefingService.stopAndUnload();
    mockPlayer = createMockPlayer();
    (createAudioPlayer as jest.Mock).mockReturnValue(mockPlayer);
    (setAudioModeAsync as jest.Mock).mockResolvedValue(undefined);
  });

  afterEach(async () => {
    await audioBriefingService.stopAndUnload();
  });

  it('loads audio, configures background playback mode, and forwards playback controls', async () => {
    const states: AudioPlaybackState[] = [];
    const unsubscribe = audioBriefingService.subscribe((s) => states.push(s));

    const ok = await audioBriefingService.loadAudio('http://100.88.127.35:5000/api/audio/stream/brief.mp3');
    expect(ok).toBe(true);
    expect(setAudioModeAsync).toHaveBeenCalledWith({
      playsInSilentMode: true,
      shouldPlayInBackground: true,
      interruptionMode: 'duckOthers',
    });
    expect(createAudioPlayer).toHaveBeenCalledWith(
      { uri: 'http://100.88.127.35:5000/api/audio/stream/brief.mp3' },
      { updateInterval: 500 }
    );
    expect(mockPlayer.shouldCorrectPitch).toBe(true);

    await audioBriefingService.play();
    expect(mockPlayer.play).toHaveBeenCalledTimes(1);

    capturedStatusListener?.({
      isLoaded: true,
      playing: true,
      currentTime: 30,
      duration: 120,
      playbackRate: 1.0,
      error: null,
    });

    await audioBriefingService.skip(15000);
    expect(mockPlayer.seekTo).toHaveBeenCalledWith(45);

    await audioBriefingService.setRate(1.5);
    expect(mockPlayer.setPlaybackRate).toHaveBeenCalledWith(1.5);

    await audioBriefingService.togglePlayPause();
    expect(mockPlayer.pause).toHaveBeenCalledTimes(1);

    await audioBriefingService.stopAndUnload();
    expect(mockRemoveListener).toHaveBeenCalled();
    expect(mockPlayer.remove).toHaveBeenCalledTimes(1);

    const last = states[states.length - 1];
    expect(last.isLoaded).toBe(false);
    expect(last.isPlaying).toBe(false);
    unsubscribe();
  });

  it('reports native status errors and load failures cleanly', async () => {
    let latest: AudioPlaybackState | null = null;
    const unsubscribe = audioBriefingService.subscribe((s) => {
      latest = s;
    });

    await audioBriefingService.loadAudio('http://example.test/briefing.mp3');
    capturedStatusListener?.({
      isLoaded: false,
      playing: false,
      currentTime: 0,
      duration: 0,
      playbackRate: 1.0,
      error: 'Decoder failed',
    });
    expect(latest!.error).toBe('Decoder failed');
    expect(latest!.isLoaded).toBe(false);

    (setAudioModeAsync as jest.Mock).mockRejectedValueOnce(new Error('Audio session unavailable'));
    const ok = await audioBriefingService.loadAudio('http://example.test/briefing-2.mp3');
    expect(ok).toBe(false);
    expect(latest!.error).toBe('Audio session unavailable');
    unsubscribe();
  });
});
