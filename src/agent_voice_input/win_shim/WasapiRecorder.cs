using System;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;

[ComImport, Guid("BCDE0395-E52F-467C-8E3D-C4579291692E")] internal class MMDeviceEnumeratorComObject { }
[ComImport, Guid("A95664D2-9614-4F35-A746-DE8DB63617E6"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
internal interface IMMDeviceEnumerator {
    [PreserveSig] int EnumAudioEndpoints(int dataFlow, int dwStateMask, out IntPtr ppDevices);
    [PreserveSig] int GetDefaultAudioEndpoint(int dataFlow, int role, out IMMDevice ppEndpoint);
    [PreserveSig] int GetDevice([MarshalAs(UnmanagedType.LPWStr)] string pwstrId, out IMMDevice ppDevice);
    [PreserveSig] int RegisterEndpointNotificationCallback(IntPtr pClient);
    [PreserveSig] int UnregisterEndpointNotificationCallback(IntPtr pClient);
}
[ComImport, Guid("D666063F-1587-4E43-81F1-B948E807363F"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
internal interface IMMDevice {
    [PreserveSig] int Activate(ref Guid iid, int dwClsCtx, IntPtr pActivationParams, [MarshalAs(UnmanagedType.IUnknown)] out object ppInterface);
    [PreserveSig] int OpenPropertyStore(int stgmAccess, out IntPtr ppProperties);
    [PreserveSig] int GetId(out IntPtr ppstrId);
    [PreserveSig] int GetState(out int pdwState);
}
[StructLayout(LayoutKind.Sequential)]
internal struct WAVEFORMATEX {
    public ushort wFormatTag, nChannels;
    public uint nSamplesPerSec, nAvgBytesPerSec;
    public ushort nBlockAlign, wBitsPerSample, cbSize;
}
[ComImport, Guid("1CB9AD4C-DBFA-4c32-B178-C2F568A703B2"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
internal interface IAudioClient {
    [PreserveSig] int Initialize(int ShareMode, uint StreamFlags, long hnsBufferDuration, long hnsPeriodicity, ref WAVEFORMATEX pFormat, IntPtr AudioSessionGuid);
    [PreserveSig] int GetBufferSize(out uint pNumBufferFrames);
    [PreserveSig] int GetStreamLatency(out long phnsLatency);
    [PreserveSig] int GetCurrentPadding(out uint pNumPaddingFrames);
    [PreserveSig] int IsFormatSupported(int ShareMode, IntPtr pFormat, out IntPtr ppClosestMatch);
    [PreserveSig] int GetMixFormat(out IntPtr ppDeviceFormat);
    [PreserveSig] int GetDevicePeriod(out long phnsDefaultDevicePeriod, out long phnsMinimumDevicePeriod);
    [PreserveSig] int Start();
    [PreserveSig] int Stop();
    [PreserveSig] int Reset();
    [PreserveSig] int SetEventHandle(IntPtr eventHandle);
    [PreserveSig] int GetService(ref Guid riid, [MarshalAs(UnmanagedType.IUnknown)] out object ppv);
}
[ComImport, Guid("C8ADBD64-E71E-48a0-A4DE-185C395CD317"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
internal interface IAudioCaptureClient {
    [PreserveSig] int GetBuffer(out IntPtr ppData, out uint pNumFramesToRead, out uint pdwFlags, out ulong pu64DevicePosition, out ulong pu64QPCPosition);
    [PreserveSig] int ReleaseBuffer(uint NumFramesRead);
    [PreserveSig] int GetNextPacketSize(out uint pNumFramesInNextPacket);
}

public static partial class VoiceWinShim {
    public static float ComputePcm16RmsLevel(byte[] pcm, int byteCount) {
        if (pcm == null || byteCount < 2) return 0f;
        int nSamples = byteCount / 2;
        double sumSq = 0.0;
        for (int i = 0; i < nSamples * 2; i += 2) {
            short s = (short)(pcm[i] | (pcm[i + 1] << 8));
            double d = (double)s;
            sumSq += d * d;
        }
        double rms = Math.Sqrt(sumSq / nSamples) / 32768.0;
        if (rms <= 1e-5) return 0f;
        double db = 20.0 * Math.Log10(rms);
        if (db <= -48.0) return 0f;
        if (db >= -14.0) return 1f;
        return (float)((db + 48.0) / 34.0);
    }

    public static int ComputeSilencePeakThreshold(double floorDbfs) {
        if (double.IsNaN(floorDbfs) || double.IsInfinity(floorDbfs)) floorDbfs = -50.0;
        if (floorDbfs < -120.0) floorDbfs = -120.0;
        if (floorDbfs > 0.0) floorDbfs = 0.0;
        int thr = (int)Math.Round(32768.0 * Math.Pow(10.0, floorDbfs / 20.0));
        if (thr < 1) return 1;
        if (thr > 32767) return 32767;
        return thr;
    }

    public sealed class InitialSilenceTracker {
        private readonly int _peakThreshold;
        private readonly int _subframeSamples;
        private readonly int _subframeBytes;
        private readonly long _ignoreSamples;
        private readonly long _activeSamples;
        private readonly long _allZeroSamples;
        private readonly long _lowLevelSamples;
        private readonly byte[] _rem;
        private int _remLen;
        private long _seenSamples;
        private long _monitoredSamples;
        private long _zeroSamples;
        private long _voicedSamples;
        private string _alerted = "";
        private bool _latched;

        public InitialSilenceTracker(int peakThreshold = 104, int sampleRate = 16000) {
            _peakThreshold = (peakThreshold < 1) ? 1 : ((peakThreshold > 32767) ? 32767 : peakThreshold);
            int sr = (sampleRate > 0) ? sampleRate : 16000;
            int sfSamples = (int)((sr * 10L) / 1000L);
            _subframeSamples = (sfSamples > 0) ? sfSamples : 1;
            _subframeBytes = _subframeSamples * 2;
            _rem = new byte[_subframeBytes];
            _ignoreSamples = (sr * 250L) / 1000L;
            _activeSamples = (sr * 120L) / 1000L;
            _allZeroSamples = sr * 2L;
            _lowLevelSamples = sr * 5L;
        }

        public bool IsLatched { get { return _latched; } }

        private string ProcessSubframe(byte[] buf, int offset, bool knownSilent) {
            int startByte = offset;
            int remSamples = _subframeSamples;
            if (_seenSamples < _ignoreSamples) {
                long skip = _ignoreSamples - _seenSamples;
                if (remSamples <= skip) {
                    _seenSamples += remSamples;
                    return null;
                }
                _seenSamples += skip;
                startByte += (int)skip * 2;
                remSamples -= (int)skip;
            }
            _seenSamples += remSamples;
            _monitoredSamples += remSamples;

            bool allZero = knownSilent || buf == null;
            int maxAbs = 0;
            if (!allZero) {
                allZero = true;
                int endByte = startByte + (remSamples * 2);
                for (int i = startByte; i + 1 < endByte; i += 2) {
                    short s = (short)(buf[i] | (buf[i + 1] << 8));
                    if (s != 0) {
                        allZero = false;
                        int a = (s == short.MinValue) ? 32768 : Math.Abs((int)s);
                        if (a > maxAbs) maxAbs = a;
                    }
                }
            }

            if (allZero) {
                _zeroSamples += remSamples;
            } else {
                _zeroSamples = 0;
                if (maxAbs >= _peakThreshold) {
                    _voicedSamples += remSamples;
                    if (_voicedSamples >= _activeSamples) {
                        _latched = true;
                        return string.IsNullOrEmpty(_alerted) ? null : "active";
                    }
                }
            }

            if (string.IsNullOrEmpty(_alerted)) {
                if (allZero && _zeroSamples >= _allZeroSamples) {
                    _alerted = "all_zero";
                    return "all_zero";
                }
                if (_monitoredSamples >= _lowLevelSamples) {
                    _alerted = "low_level";
                    return "low_level";
                }
            }
            return null;
        }

        public string FeedPcm16(byte[] pcm, int byteCount, bool silentFlag) {
            if (_latched || byteCount <= 0) return null;
            bool alertedBefore = !string.IsNullOrEmpty(_alerted);
            string pendingEvent = null;

            if (silentFlag || pcm == null) {
                int remBytes = byteCount;
                if (_remLen > 0) {
                    int need = _subframeBytes - _remLen;
                    if (remBytes < need) {
                        Array.Clear(_rem, _remLen, remBytes);
                        _remLen += remBytes;
                        return null;
                    }
                    Array.Clear(_rem, _remLen, need);
                    _remLen = 0;
                    remBytes -= need;
                    string ev0 = ProcessSubframe(_rem, 0, false);
                    if (_latched) return (ev0 == "active" && alertedBefore) ? "active" : null;
                    if (ev0 != null) pendingEvent = ev0;
                }
                while (remBytes >= _subframeBytes) {
                    remBytes -= _subframeBytes;
                    string ev = ProcessSubframe(null, 0, true);
                    if (_latched) return (ev == "active" && alertedBefore) ? "active" : null;
                    if (ev != null && pendingEvent == null) pendingEvent = ev;
                }
                if (remBytes > 0) {
                    Array.Clear(_rem, 0, remBytes);
                    _remLen = remBytes;
                }
                return pendingEvent;
            }

            int avail = Math.Min(byteCount, pcm.Length);
            if (avail <= 0) return null;
            int pos = 0;
            if (_remLen > 0) {
                int need = _subframeBytes - _remLen;
                if (avail < need) {
                    Buffer.BlockCopy(pcm, 0, _rem, _remLen, avail);
                    _remLen += avail;
                    return null;
                }
                Buffer.BlockCopy(pcm, 0, _rem, _remLen, need);
                _remLen = 0;
                pos = need;
                string ev0 = ProcessSubframe(_rem, 0, false);
                if (_latched) return (ev0 == "active" && alertedBefore) ? "active" : null;
                if (ev0 != null) pendingEvent = ev0;
            }
            while (pos + _subframeBytes <= avail) {
                string ev = ProcessSubframe(pcm, pos, false);
                pos += _subframeBytes;
                if (_latched) return (ev == "active" && alertedBefore) ? "active" : null;
                if (ev != null && pendingEvent == null) pendingEvent = ev;
            }
            if (pos < avail) {
                int tail = avail - pos;
                Buffer.BlockCopy(pcm, pos, _rem, 0, tail);
                _remLen = tail;
            }
            return pendingEvent;
        }
    }

    public static void SetExternalAudioLevel(float level) {
        float clamped = (level < 0f) ? 0f : ((level > 1f) ? 1f : level);
        _extLevel = clamped;
        Interlocked.Exchange(ref _extLevelTick, (long)GetTickCount64());
    }

    public static float GetLiveAudioLevel() {
        RecSession s = _recSess;
        if (s != null && s.Run) return ((long)GetTickCount64() - Interlocked.Read(ref s.LevelTick) <= 260L) ? s.Level : 0f;
        if ((long)GetTickCount64() - Interlocked.Read(ref _extLevelTick) <= 260L) return _extLevel;
        return 0f;
    }

    private const int AUDCLNT_S_BUFFER_EMPTY = 0x08890001;
    private const long WasapiStartupFirstFrameTimeoutMs = 6000L;
    private const long WasapiStartupInitTimeoutMs = 7000L;
    private const long WasapiStallTimeoutMs = 900L;
    private const long WasapiReopenVerifyTimeoutMs = 500L;
    private const long WasapiStartupProbeMs = 1800L;
    private const long WasapiStartupReopenBackoffMs = 150L;
    private const long WasapiStartupReopenMinRemainMs = 1500L;
    private const int WasapiStartupMaxReopens = 1;

    private sealed class RecSession {
        public volatile bool Run = true;
        public volatile bool InitOk = false;
        public volatile bool InitDone = false;
        public volatile string Err = "";
        public volatile int StartupReopenCount = 0;
        public volatile float Level = 0f;
        public long LevelTick = 0L;
        public long RecGen = 0L;
        public long MaxDurationMs = 0L;
        public bool WorkerDone = false;
        public bool Abandoned = false;
        public Thread Worker;
        public ManualResetEvent InitEvt;
        public ManualResetEvent StopEvt;
        public MemoryStream Pcm;
        public void DisposeResources() {
            if (InitEvt != null) { try { InitEvt.Dispose(); } catch { } InitEvt = null; }
            if (StopEvt != null) { try { StopEvt.Dispose(); } catch { } StopEvt = null; }
            if (Pcm != null) { try { Pcm.Dispose(); } catch { } Pcm = null; }
        }
    }
    private sealed class PendingRecStart {
        public RecSession Session;
        public int SeqId;
        public long RecGen;
        public long StartTick;
    }
    private sealed class StoppedRecSlot {
        public long RecGen = 0L;
        public byte[] WavBytes = new byte[0];
        public int PcmBytes = 0;
        public string Err = "";
    }
    private static readonly object _recSync = new object();
    private static volatile RecSession _recSess = null;
    private static volatile PendingRecStart _pendingRecStart = null;
    private static StoppedRecSlot _stoppedRecSlot = null;
    private static System.Windows.Forms.Timer _recStartWatchdogTimer = null;
    private static volatile float _extLevel = 0f;
    private static long _extLevelTick = 0L;

    private static void WriteZeros(MemoryStream dst, byte[] zeros, int byteCount) {
        int rem = byteCount;
        while (rem > 0) { int chunk = Math.Min(rem, zeros.Length); dst.Write(zeros, 0, chunk); rem -= chunk; }
    }

    public static byte[] BuildPcm16MonoWav(byte[] pcm, int pcmLen, int sr) {
        byte[] buf = new byte[44 + pcmLen];
        Encoding.ASCII.GetBytes("RIFF").CopyTo(buf, 0); BitConverter.GetBytes(36 + pcmLen).CopyTo(buf, 4);
        Encoding.ASCII.GetBytes("WAVEfmt ").CopyTo(buf, 8); BitConverter.GetBytes(16).CopyTo(buf, 16);
        BitConverter.GetBytes((short)1).CopyTo(buf, 20); BitConverter.GetBytes((short)1).CopyTo(buf, 22);
        BitConverter.GetBytes(sr).CopyTo(buf, 24); BitConverter.GetBytes(sr * 2).CopyTo(buf, 28);
        BitConverter.GetBytes((short)2).CopyTo(buf, 32); BitConverter.GetBytes((short)16).CopyTo(buf, 34);
        Encoding.ASCII.GetBytes("data").CopyTo(buf, 36); BitConverter.GetBytes(pcmLen).CopyTo(buf, 40);
        Buffer.BlockCopy(pcm, 0, buf, 44, pcmLen);
        return buf;
    }

    private static void EnqueueAudioEvent(string kind, string reason, int gapMs, long recGen) {
        EvtQueue.Enqueue(new ShimEvent { Kind = kind, Reason = reason ?? "", GapMs = gapMs, RecGen = recGen, TsMs = GetTickCount64() });
        if (_mainTid != 0) PostThreadMessage(_mainTid, WM_APP_WAKE, IntPtr.Zero, IntPtr.Zero);
    }

    public static long ComputeMaxDurationMs(double maxDurationSec) {
        if (double.IsNaN(maxDurationSec) || double.IsInfinity(maxDurationSec) || maxDurationSec <= 0.0) return 0L;
        double ms = Math.Round(maxDurationSec * 1000.0);
        if (ms < 1.0) return 1L;
        if (ms > 31536000000.0) return 31536000000L;
        return (long)ms;
    }

    public static bool ShouldEmitRecMaxDuration(long recStartTick, long nowTick, long maxDurationMs, bool alreadyFired) {
        if (alreadyFired || maxDurationMs <= 0L) return false;
        return ElapsedStopwatchMs(recStartTick, nowTick) >= maxDurationMs;
    }

    public static string ClassifyWasapiStartHr(int hr) {
        if (hr == unchecked((int)0x80070490)) return "no_mic:0x80070490";
        if (hr == unchecked((int)0x80070005)) return "mic_permission:0x80070005";
        return string.Format(CultureInfo.InvariantCulture, "mic_busy:0x{0:X8}", (uint)hr);
    }

    private static bool IsWasapiStartAborted(RecSession sess) {
        if (sess == null || !sess.Run || StdinClosed) return true;
        ManualResetEvent se = sess.StopEvt;
        return (se != null) && se.WaitOne(0);
    }

    public static long ComputeWasapiStartupRemainingMs(long startupTick, long nowTick) {
        long rem = WasapiStartupFirstFrameTimeoutMs - ElapsedStopwatchMs(startupTick, nowTick);
        return (rem > 0L) ? rem : 0L;
    }

    public static bool ShouldWasapiStartupReopen(
        bool loopback,
        bool aborted,
        int failHr,
        bool endpointInactive,
        long pcmBytes,
        bool hasInitialDeviceId,
        int reopensDone,
        long remainingMs) {
        return !loopback
            && !aborted
            && failHr == 0
            && !endpointInactive
            && pcmBytes == 0L
            && hasInitialDeviceId
            && reopensDone < WasapiStartupMaxReopens
            && remainingMs >= (WasapiStartupReopenBackoffMs + WasapiStartupReopenMinRemainMs);
    }

    public static bool ShouldProceedWasapiStartupReopenAfterBackoff(
        bool aborted,
        bool initialEndpointActive,
        out string abortErr) {
        if (aborted) {
            abortErr = "mic_busy:wasapi_aborted";
            return false;
        }
        if (!initialEndpointActive) {
            abortErr = "no_mic:wasapi_endpoint_inactive";
            return false;
        }
        abortErr = "";
        return true;
    }

    private static void ReleaseWasapiStream(ref IAudioCaptureClient cap, ref IAudioClient client, bool started) {
        if (started && client != null) { try { client.Stop(); } catch { } }
        if (cap != null) { try { Marshal.ReleaseComObject(cap); } catch { } cap = null; }
        if (client != null) { try { Marshal.ReleaseComObject(client); } catch { } client = null; }
    }

    private static string OpenWasapiStreamOnDevice(IMMDevice dev, bool loopback, out IAudioClient client, out IAudioCaptureClient cap, out int failHr, RecSession abortSess = null) {
        client = null; cap = null; failHr = 0;
        if (abortSess != null && IsWasapiStartAborted(abortSess)) return "mic_busy:wasapi_aborted";
        Guid iidCli = new Guid("1CB9AD4C-DBFA-4c32-B178-C2F568A703B2");
        object oCli = null;
        int hr = dev.Activate(ref iidCli, 23, IntPtr.Zero, out oCli);
        if (hr < 0 || oCli == null) {
            failHr = (hr < 0) ? hr : unchecked((int)0x80004005);
            return ClassifyWasapiStartHr(failHr);
        }
        client = (IAudioClient)oCli;
        if (abortSess != null && IsWasapiStartAborted(abortSess)) {
            ReleaseWasapiStream(ref cap, ref client, false);
            return "mic_busy:wasapi_aborted";
        }
        WAVEFORMATEX wf = new WAVEFORMATEX { wFormatTag = 1, nChannels = 1, nSamplesPerSec = 16000, wBitsPerSample = 16, nBlockAlign = 2, nAvgBytesPerSec = 32000, cbSize = 0 };
        uint sflags = 0x88000000u | (loopback ? 0x00020000u : 0u);
        hr = client.Initialize(0, sflags, 10000000L, 0L, ref wf, IntPtr.Zero);
        if (hr < 0) {
            failHr = hr;
            ReleaseWasapiStream(ref cap, ref client, false);
            return ClassifyWasapiStartHr(hr);
        }
        if (abortSess != null && IsWasapiStartAborted(abortSess)) {
            ReleaseWasapiStream(ref cap, ref client, false);
            return "mic_busy:wasapi_aborted";
        }
        Guid iidCap = new Guid("C8ADBD64-E71E-48a0-A4DE-185C395CD317");
        object oCap = null;
        hr = client.GetService(ref iidCap, out oCap);
        if (hr < 0 || oCap == null) {
            failHr = (hr < 0) ? hr : unchecked((int)0x80004005);
            ReleaseWasapiStream(ref cap, ref client, false);
            return ClassifyWasapiStartHr(failHr);
        }
        cap = (IAudioCaptureClient)oCap;
        if (abortSess != null && IsWasapiStartAborted(abortSess)) {
            ReleaseWasapiStream(ref cap, ref client, false);
            return "mic_busy:wasapi_aborted";
        }
        hr = client.Start();
        if (hr < 0) {
            failHr = hr;
            ReleaseWasapiStream(ref cap, ref client, false);
            return ClassifyWasapiStartHr(hr);
        }
        return "";
    }

    private static bool IsEndpointStillActive(IMMDeviceEnumerator enumObj, string deviceId) {
        if (enumObj == null || string.IsNullOrEmpty(deviceId)) return true;
        IMMDevice curDev = null;
        try {
            int hr = enumObj.GetDevice(deviceId, out curDev);
            if (hr < 0 || curDev == null) return false;
            int state = 0;
            hr = curDev.GetState(out state);
            return (hr >= 0) && ((state & 1) != 0);
        } catch {
            return false;
        } finally {
            if (curDev != null) { try { Marshal.ReleaseComObject(curDev); } catch { } }
        }
    }

    public static bool ProbeDefaultWasapiCapture(out string stateDesc) {
        stateDesc = "";
        IMMDeviceEnumerator en = null;
        IMMDevice dev = null;
        try {
            en = (IMMDeviceEnumerator)(new MMDeviceEnumeratorComObject());
            int hr = en.GetDefaultAudioEndpoint(1, 0, out dev);
            if (hr < 0 || dev == null) {
                stateDesc = string.Format(CultureInfo.InvariantCulture, "no_default:0x{0:X8}", (uint)hr);
                return false;
            }
            int state = 0;
            hr = dev.GetState(out state);
            if (hr < 0) {
                stateDesc = string.Format(CultureInfo.InvariantCulture, "get_state_failed:0x{0:X8}", (uint)hr);
                return false;
            }
            bool active = (state & 1) != 0;
            stateDesc = active ? "active" : string.Format(CultureInfo.InvariantCulture, "inactive:{0}", state);
            return active;
        } catch (Exception ex) {
            stateDesc = "exc:" + ex.GetType().Name;
            return false;
        } finally {
            if (dev != null) { try { Marshal.ReleaseComObject(dev); } catch { } }
            if (en != null) { try { Marshal.ReleaseComObject(en); } catch { } }
        }
    }

    private static int DrainWasapiPackets(RecSession sess, IAudioCaptureClient cap, MemoryStream dst, byte[] zeros, ref byte[] scratch, out bool gotFrames, InitialSilenceTracker silenceTracker = null) {
        gotFrames = false;
        uint pkt = 0;
        int hr = cap.GetNextPacketSize(out pkt);
        if (hr < 0) { sess.Level = 0f; return hr; }
        while (pkt > 0) {
            IntPtr pData; uint frames, flags; ulong dpos, qpos;
            hr = cap.GetBuffer(out pData, out frames, out flags, out dpos, out qpos);
            if (hr < 0) { sess.Level = 0f; return hr; }
            if (hr == AUDCLNT_S_BUFFER_EMPTY || frames == 0) {
                cap.ReleaseBuffer(0);
                break;
            }
            int nBytes = (int)(frames * 2);
            if (nBytes > 0) {
                string silEv = null;
                if ((flags & 2u) != 0 || pData == IntPtr.Zero) {
                    sess.Level = 0f;
                    Interlocked.Exchange(ref sess.LevelTick, (long)GetTickCount64());
                    WriteZeros(dst, zeros, nBytes);
                    if (silenceTracker != null) silEv = silenceTracker.FeedPcm16(null, nBytes, true);
                } else {
                    if (scratch == null || scratch.Length < nBytes) scratch = new byte[Math.Max(nBytes, 8192)];
                    Marshal.Copy(pData, scratch, 0, nBytes);
                    dst.Write(scratch, 0, nBytes);
                    sess.Level = ComputePcm16RmsLevel(scratch, nBytes);
                    Interlocked.Exchange(ref sess.LevelTick, (long)GetTickCount64());
                    if (silenceTracker != null) silEv = silenceTracker.FeedPcm16(scratch, nBytes, false);
                }
                if (!string.IsNullOrEmpty(silEv) && sess.Run) {
                    if (silEv == "active") EnqueueAudioEvent("rec_audio_active", "", 0, sess.RecGen);
                    else EnqueueAudioEvent("rec_silent", silEv, 0, sess.RecGen);
                }
                gotFrames = true;
            }
            hr = cap.ReleaseBuffer(frames);
            if (hr < 0) { sess.Level = 0f; return hr; }
            hr = cap.GetNextPacketSize(out pkt);
            if (hr < 0) { sess.Level = 0f; return hr; }
        }
        return 0;
    }

    private static bool WaitForWasapiPacket(RecSession sess, IMMDeviceEnumerator en, string deviceId, IAudioCaptureClient cap, MemoryStream dst, byte[] zeros, ref byte[] scratch, long timeoutMs, out long packetTick, out int failHr, out bool endpointInactive, InitialSilenceTracker silenceTracker = null) {
        long startTick = Stopwatch.GetTimestamp();
        long devCheckTick = startTick;
        packetTick = startTick;
        failHr = 0;
        endpointInactive = false;
        while (sess.Run && !StdinClosed) {
            bool gotFrames;
            int hr = DrainWasapiPackets(sess, cap, dst, zeros, ref scratch, out gotFrames, silenceTracker);
            long nowTick = Stopwatch.GetTimestamp();
            if (hr < 0) {
                failHr = hr;
                endpointInactive = !string.IsNullOrEmpty(deviceId) && !IsEndpointStillActive(en, deviceId);
                return false;
            }
            if (gotFrames) {
                packetTick = nowTick;
                return true;
            }
            if (ElapsedStopwatchMs(devCheckTick, nowTick) >= 200L) {
                devCheckTick = nowTick;
                if (!string.IsNullOrEmpty(deviceId) && !IsEndpointStillActive(en, deviceId)) {
                    endpointInactive = true;
                    return false;
                }
            }
            long elapsed = ElapsedStopwatchMs(startTick, nowTick);
            if (elapsed >= timeoutMs) return false;
            int waitMs = (int)Math.Min(10L, Math.Max(1L, timeoutMs - elapsed));
            if (sess.StopEvt.WaitOne(waitMs)) break;
        }
        return false;
    }

    private static bool HasPendingStopOrQuitCmd() {
        foreach (QueuedCmd item in CmdQueue) {
            string raw = (item != null) ? item.Line : null;
            if (string.IsNullOrEmpty(raw)) continue;
            string s = raw.TrimStart();
            if (s.StartsWith("{\"cmd\":\"rec_stop\"", StringComparison.Ordinal) ||
                s.StartsWith("{\"cmd\": \"rec_stop\"", StringComparison.Ordinal) ||
                s.StartsWith("{\"cmd\":\"rec_cancel\"", StringComparison.Ordinal) ||
                s.StartsWith("{\"cmd\": \"rec_cancel\"", StringComparison.Ordinal) ||
                s.StartsWith("{\"cmd\":\"quit\"", StringComparison.Ordinal) ||
                s.StartsWith("{\"cmd\": \"quit\"", StringComparison.Ordinal)) {
                return true;
            }
        }
        return false;
    }

    public static void ReleaseStoppedRecording(long recGen = 0L) {
        lock (_recSync) {
            if (_stoppedRecSlot != null && (recGen <= 0L || _stoppedRecSlot.RecGen == recGen)) {
                _stoppedRecSlot = null;
            }
        }
    }

    public static void CancelRecording(long recGen = 0L) {
        int dummyBytes; string dummyErr;
        StopRecording(recGen, out dummyBytes, out dummyErr, false);
        ReleaseStoppedRecording(recGen);
    }

    public static string StartRecording(bool loopback = false) {
        string err;
        return StartRecording(loopback, 0L, out err) ? "" : err;
    }

    public static bool StartRecording(bool loopback, out string error) {
        return StartRecording(loopback, 0L, out error);
    }

    public static bool StartRecording(bool loopback, long recGen, out string error) {
        int unusedAbortedSeq; string unusedAbortedErr;
        AbortPendingStartIfMatching(0L, out unusedAbortedSeq, out unusedAbortedErr);
        int dummyBytes; string dummyErr;
        StopRecording(0L, out dummyBytes, out dummyErr, false);
        ReleaseStoppedRecording(0L);
        RecSession sess = LaunchWasapiRecSession(loopback, recGen);
        long waitStartTick = Stopwatch.GetTimestamp();
        bool initSignaled = false;
        bool waitAborted = false;
        while (true) {
            if (sess.InitEvt.WaitOne(15)) { initSignaled = true; break; }
            MSG pm;
            PeekMessage(out pm, IntPtr.Zero, 0, 0, 0);
            if (StdinClosed || HasPendingStopOrQuitCmd()) { waitAborted = true; break; }
            if (ElapsedStopwatchMs(waitStartTick, Stopwatch.GetTimestamp()) >= 7000L) break;
        }
        if (initSignaled && sess.InitOk && !waitAborted && !StdinClosed && !HasPendingStopOrQuitCmd()) {
            lock (_recSync) {
                if (sess.InitEvt != null) { try { sess.InitEvt.Dispose(); } catch { } sess.InitEvt = null; }
                _recSess = sess;
            }
            error = "";
            return true;
        }
        AbortPendingSession(sess, initSignaled);
        if (!initSignaled && !waitAborted) {
            error = "mic_busy:wasapi_init_timeout";
        } else if (waitAborted && string.IsNullOrEmpty(sess.Err)) {
            error = "mic_busy:wasapi_aborted";
        } else {
            error = string.IsNullOrEmpty(sess.Err) ? "mic_busy:wasapi_init_failed" : sess.Err;
        }
        return false;
    }

    private static void StopRecStartWatchdog() {
        if (_recStartWatchdogTimer != null) {
            try { _recStartWatchdogTimer.Stop(); } catch { }
        }
    }

    private static void DisposeRecStartWatchdog() {
        if (_recStartWatchdogTimer != null) {
            try { _recStartWatchdogTimer.Stop(); _recStartWatchdogTimer.Dispose(); } catch { }
            _recStartWatchdogTimer = null;
        }
    }

    private static void ArmRecStartWatchdog() {
        if (_mainTid == 0) return;
        try {
            if (_recStartWatchdogTimer == null) {
                _recStartWatchdogTimer = new System.Windows.Forms.Timer();
                _recStartWatchdogTimer.Tick += (s, e) => {
                    PendingRecStart p = _pendingRecStart;
                    if (p == null || (p.Session != null && p.Session.InitDone)) {
                        StopRecStartWatchdog();
                        return;
                    }
                    long elapsed = ElapsedStopwatchMs(p.StartTick, Stopwatch.GetTimestamp());
                    long rem = WasapiStartupInitTimeoutMs - elapsed;
                    if (rem > 0L) {
                        _recStartWatchdogTimer.Interval = (int)Math.Max(15L, Math.Min(rem + 10L, WasapiStartupInitTimeoutMs));
                        return;
                    }
                    StopRecStartWatchdog();
                    if (_mainTid != 0) PostThreadMessage(_mainTid, WM_APP_WAKE, IntPtr.Zero, IntPtr.Zero);
                };
            }
            _recStartWatchdogTimer.Stop();
            _recStartWatchdogTimer.Interval = (int)WasapiStartupInitTimeoutMs + 20;
            _recStartWatchdogTimer.Start();
        } catch { }
    }

    private static void AbortPendingSession(RecSession sess, bool initSignaled) {
        if (sess == null) return;
        sess.Run = false;
        try { ManualResetEvent se = sess.StopEvt; if (se != null) se.Set(); } catch { }
        bool joined = false;
        if (sess.Worker != null) {
            try { joined = sess.Worker.Join(initSignaled ? 500 : 300); } catch { }
        } else {
            joined = true;
        }
        bool disposeNow = joined;
        if (!disposeNow) {
            lock (_recSync) {
                if (sess.WorkerDone) disposeNow = true;
                else sess.Abandoned = true;
            }
        }
        if (disposeNow) sess.DisposeResources();
    }

    private static RecSession LaunchWasapiRecSession(bool loopback, long recGen, int silencePeakThreshold = 104, double maxDurationSec = 0.0) {
        RecSession sess = new RecSession {
            RecGen = recGen,
            MaxDurationMs = ComputeMaxDurationMs(maxDurationSec),
            InitEvt = new ManualResetEvent(false),
            StopEvt = new ManualResetEvent(false),
            Pcm = new MemoryStream(64000)
        };
        Thread t = new Thread(() => {
            IMMDeviceEnumerator en = null; IMMDevice dev = null; IAudioClient client = null; IAudioCaptureClient cap = null;
            bool started = false;
            bool initNotified = false;
            InitialSilenceTracker silenceTracker = loopback ? null : new InitialSilenceTracker(silencePeakThreshold, 16000);
            try {
                long startupTick = Stopwatch.GetTimestamp();
                en = (IMMDeviceEnumerator)(new MMDeviceEnumeratorComObject());
                if (IsWasapiStartAborted(sess)) { sess.Err = "mic_busy:wasapi_aborted"; return; }
                int hr = en.GetDefaultAudioEndpoint(loopback ? 0 : 1, 0, out dev);
                if (hr < 0 || dev == null) {
                    sess.Err = ClassifyWasapiStartHr((hr < 0) ? hr : unchecked((int)0x80070490));
                    return;
                }
                if (IsWasapiStartAborted(sess)) { sess.Err = "mic_busy:wasapi_aborted"; return; }
                string initialDeviceId = "";
                IntPtr idPtr = IntPtr.Zero;
                int idHr = dev.GetId(out idPtr);
                if (idHr >= 0 && idPtr != IntPtr.Zero) {
                    try { initialDeviceId = Marshal.PtrToStringUni(idPtr) ?? ""; }
                    finally { Marshal.FreeCoTaskMem(idPtr); }
                }
                int openHr;
                string openErr = OpenWasapiStreamOnDevice(dev, loopback, out client, out cap, out openHr, sess);
                if (!string.IsNullOrEmpty(openErr)) { sess.Err = openErr; return; }
                started = true;
                if (IsWasapiStartAborted(sess)) { sess.Err = "mic_busy:wasapi_aborted"; return; }
                byte[] zeros = new byte[8192]; byte[] scratch = null;
                long lastPacketTick = Stopwatch.GetTimestamp();
                long lastDeviceCheckTick = lastPacketTick;
                if (!loopback) {
                    int initHr = 0; bool initInactive = false;
                    long remBeforeProbe = ComputeWasapiStartupRemainingMs(startupTick, Stopwatch.GetTimestamp());
                    long probeWaitMs = Math.Min(WasapiStartupProbeMs, remBeforeProbe);
                    bool gotInitPacket = (probeWaitMs > 0L) && WaitForWasapiPacket(
                        sess, en, initialDeviceId, cap, sess.Pcm, zeros, ref scratch,
                        probeWaitMs, out lastPacketTick, out initHr, out initInactive, silenceTracker);
                    if (!gotInitPacket) {
                        long remAfterProbe = ComputeWasapiStartupRemainingMs(startupTick, Stopwatch.GetTimestamp());
                        bool abortedNow = IsWasapiStartAborted(sess);
                        if (ShouldWasapiStartupReopen(
                            loopback, abortedNow, initHr, initInactive,
                            sess.Pcm.Length, !string.IsNullOrEmpty(initialDeviceId),
                            sess.StartupReopenCount, remAfterProbe)) {
                            ReleaseWasapiStream(ref cap, ref client, started);
                            started = false;
                            if (dev != null) { try { Marshal.ReleaseComObject(dev); } catch { } dev = null; }
                            if (en != null) { try { Marshal.ReleaseComObject(en); } catch { } en = null; }
                            if (sess.StopEvt.WaitOne((int)WasapiStartupReopenBackoffMs) || IsWasapiStartAborted(sess)) {
                                sess.Err = "mic_busy:wasapi_aborted";
                                return;
                            }
                            en = (IMMDeviceEnumerator)(new MMDeviceEnumeratorComObject());
                            bool postBackoffAborted = IsWasapiStartAborted(sess);
                            bool initialStillActive = !postBackoffAborted && IsEndpointStillActive(en, initialDeviceId);
                            string postBackoffErr;
                            if (!ShouldProceedWasapiStartupReopenAfterBackoff(
                                postBackoffAborted,
                                initialStillActive,
                                out postBackoffErr)) {
                                sess.Err = postBackoffErr;
                                return;
                            }
                            sess.StartupReopenCount = 1;
                            hr = en.GetDefaultAudioEndpoint(1, 0, out dev);
                            if (hr < 0 || dev == null) {
                                sess.Err = ClassifyWasapiStartHr((hr < 0) ? hr : unchecked((int)0x80070490));
                                return;
                            }
                            initialDeviceId = "";
                            idPtr = IntPtr.Zero;
                            idHr = dev.GetId(out idPtr);
                            if (idHr >= 0 && idPtr != IntPtr.Zero) {
                                try { initialDeviceId = Marshal.PtrToStringUni(idPtr) ?? ""; }
                                finally { Marshal.FreeCoTaskMem(idPtr); }
                            }
                            if (IsWasapiStartAborted(sess)) { sess.Err = "mic_busy:wasapi_aborted"; return; }
                            openErr = OpenWasapiStreamOnDevice(dev, loopback, out client, out cap, out openHr, sess);
                            if (!string.IsNullOrEmpty(openErr)) { sess.Err = openErr; return; }
                            started = true;
                            if (IsWasapiStartAborted(sess)) { sess.Err = "mic_busy:wasapi_aborted"; return; }
                            long remWaitMs = ComputeWasapiStartupRemainingMs(startupTick, Stopwatch.GetTimestamp());
                            if (remWaitMs > 0L) {
                                gotInitPacket = WaitForWasapiPacket(
                                    sess, en, initialDeviceId, cap, sess.Pcm, zeros, ref scratch,
                                    remWaitMs, out lastPacketTick, out initHr, out initInactive, silenceTracker);
                            }
                        } else if (!abortedNow && initHr == 0 && !initInactive && remAfterProbe > 0L) {
                            gotInitPacket = WaitForWasapiPacket(
                                sess, en, initialDeviceId, cap, sess.Pcm, zeros, ref scratch,
                                remAfterProbe, out lastPacketTick, out initHr, out initInactive, silenceTracker);
                        }
                    }
                    if (!gotInitPacket) {
                        sess.Err = initInactive ? "no_mic:wasapi_endpoint_inactive"
                                 : (initHr < 0) ? ClassifyWasapiStartHr(initHr)
                                 : IsWasapiStartAborted(sess) ? "mic_busy:wasapi_aborted"
                                 : "mic_busy:wasapi_startup_no_frames";
                        return;
                    }
                    lastDeviceCheckTick = lastPacketTick;
                }
                sess.InitOk = true;
                initNotified = true;
                try { ManualResetEvent ie = sess.InitEvt; if (ie != null) ie.Set(); } catch { }
                sess.InitDone = true;
                if (_mainTid != 0) PostThreadMessage(_mainTid, WM_APP_WAKE, IntPtr.Zero, IntPtr.Zero);
                long recStartTick = Stopwatch.GetTimestamp();
                bool maxDurFired = false;
                int reopenCount = 0;
                while (sess.Run && !sess.StopEvt.WaitOne(10)) {
                    bool gotFrames;
                    int drainHr = DrainWasapiPackets(sess, cap, sess.Pcm, zeros, ref scratch, out gotFrames, silenceTracker);
                    long nowTick = Stopwatch.GetTimestamp();
                    if (gotFrames) lastPacketTick = nowTick;
                    if (drainHr >= 0 && ElapsedStopwatchMs(lastDeviceCheckTick, nowTick) >= 200L) {
                        lastDeviceCheckTick = nowTick;
                        if (!string.IsNullOrEmpty(initialDeviceId) && !IsEndpointStillActive(en, initialDeviceId)) {
                            sess.Err = "wasapi_device_unplugged";
                            if (sess.Run) EnqueueAudioEvent("rec_lost", sess.Err, 0, sess.RecGen);
                            break;
                        }
                    }
                    if (drainHr >= 0 && ShouldEmitRecMaxDuration(recStartTick, nowTick, sess.MaxDurationMs, maxDurFired) && sess.Run && !StdinClosed && !sess.StopEvt.WaitOne(0)) {
                        maxDurFired = true;
                        EnqueueAudioEvent("rec_max_duration", "", 0, sess.RecGen);
                    }
                    bool stalled = (!loopback) && (drainHr >= 0) && (ElapsedStopwatchMs(lastPacketTick, nowTick) > WasapiStallTimeoutMs);
                    if (drainHr < 0 || stalled) {
                        int failStreamHr = drainHr;
                        if (!string.IsNullOrEmpty(initialDeviceId) && !IsEndpointStillActive(en, initialDeviceId)) {
                            sess.Err = "wasapi_device_unplugged";
                            if (sess.Run) EnqueueAudioEvent("rec_lost", sess.Err, 0, sess.RecGen);
                            break;
                        }
                        bool reopened = false;
                        if (!string.IsNullOrEmpty(initialDeviceId) && reopenCount < 3 && sess.Run && !StdinClosed) {
                            reopenCount++;
                            ReleaseWasapiStream(ref cap, ref client, started);
                            started = false;
                            if (dev != null) { try { Marshal.ReleaseComObject(dev); } catch { } dev = null; }
                            int[] retryDelaysMs = new int[] { 0, 150, 300 };
                            for (int attempt = 0; attempt < retryDelaysMs.Length && sess.Run && !StdinClosed; attempt++) {
                                if (retryDelaysMs[attempt] > 0) {
                                    if (sess.StopEvt.WaitOne(retryDelaysMs[attempt]) || !sess.Run || StdinClosed) break;
                                }
                                if (!IsEndpointStillActive(en, initialDeviceId)) {
                                    sess.Err = "wasapi_device_unplugged";
                                    break;
                                }
                                IMMDevice reDev = null;
                                int ghr = en.GetDevice(initialDeviceId, out reDev);
                                if (ghr >= 0 && reDev != null) {
                                    IAudioClient reCli; IAudioCaptureClient reCap; int reOpenHr;
                                    string reErr = OpenWasapiStreamOnDevice(reDev, loopback, out reCli, out reCap, out reOpenHr);
                                    if (string.IsNullOrEmpty(reErr) && reCli != null && reCap != null) {
                                        dev = reDev; client = reCli; cap = reCap; started = true;
                                        reopened = true;
                                        break;
                                    }
                                    try { Marshal.ReleaseComObject(reDev); } catch { }
                                    if (reOpenHr < 0 && failStreamHr >= 0) failStreamHr = reOpenHr;
                                } else {
                                    if (reDev != null) { try { Marshal.ReleaseComObject(reDev); } catch { } }
                                    if (ghr < 0 && failStreamHr >= 0) failStreamHr = ghr;
                                }
                            }
                        }
                        if (!sess.Run) break;
                        if (reopened) {
                            bool verifiedRecovery = loopback;
                            long resumeTick = Stopwatch.GetTimestamp();
                            using (MemoryStream reopenPcm = new MemoryStream(4096)) {
                                if (!loopback) {
                                    int reHr; bool reInactive;
                                    verifiedRecovery = WaitForWasapiPacket(sess, en, initialDeviceId, cap, reopenPcm, zeros, ref scratch, WasapiReopenVerifyTimeoutMs, out resumeTick, out reHr, out reInactive);
                                    if (!verifiedRecovery) {
                                        if (reHr < 0 && failStreamHr >= 0) failStreamHr = reHr;
                                        if (reInactive) sess.Err = "wasapi_device_unplugged";
                                    }
                                }
                                if (verifiedRecovery) {
                                    if (sess.Run || reopenPcm.Length > 0) {
                                        long rawGapMs = ElapsedStopwatchMs(lastPacketTick, resumeTick) - (reopenPcm.Length / 32L);
                                        int gapMs = (rawGapMs < 0L) ? 0 : ((rawGapMs > 30000L) ? 30000 : (int)rawGapMs);
                                        WriteZeros(sess.Pcm, zeros, gapMs * 32);
                                        if (reopenPcm.Length > 0) {
                                            reopenPcm.WriteTo(sess.Pcm);
                                        } else {
                                            sess.Level = 0f;
                                            Interlocked.Exchange(ref sess.LevelTick, (long)GetTickCount64());
                                        }
                                        if (sess.Run && !StdinClosed) {
                                            lastPacketTick = resumeTick;
                                            lastDeviceCheckTick = resumeTick;
                                            silenceTracker = null;
                                            EnqueueAudioEvent("rec_recovered", "", gapMs, sess.RecGen);
                                            continue;
                                        }
                                    }
                                    break;
                                }
                            }
                        }
                        if (string.IsNullOrEmpty(sess.Err)) {
                            sess.Err = (failStreamHr < 0)
                                ? string.Format(CultureInfo.InvariantCulture, "wasapi_stream_lost:0x{0:X8}", (uint)failStreamHr)
                                : "wasapi_stream_stalled";
                        }
                        if (sess.Run) EnqueueAudioEvent("rec_lost", sess.Err, 0, sess.RecGen);
                        break;
                    }
                }
                if (started && cap != null && string.IsNullOrEmpty(sess.Err)) {
                    bool tailFrames;
                    DrainWasapiPackets(sess, cap, sess.Pcm, zeros, ref scratch, out tailFrames);
                }
            } catch (Exception ex) {
                if (!sess.InitOk) {
                    sess.Err = "mic_busy:exc:" + ex.GetType().Name + ":" + ex.Message;
                } else {
                    sess.Err = "wasapi_stream_lost:" + ex.GetType().Name + ":" + ex.Message;
                    if (sess.Run) EnqueueAudioEvent("rec_lost", sess.Err, 0, sess.RecGen);
                }
            } finally {
                sess.Level = 0f;
                ReleaseWasapiStream(ref cap, ref client, started);
                if (dev != null) { try { Marshal.ReleaseComObject(dev); } catch { } }
                if (en != null) { try { Marshal.ReleaseComObject(en); } catch { } }
                if (!initNotified) {
                    try { ManualResetEvent ie = sess.InitEvt; if (ie != null) ie.Set(); } catch { }
                    sess.InitDone = true;
                    if (_mainTid != 0) PostThreadMessage(_mainTid, WM_APP_WAKE, IntPtr.Zero, IntPtr.Zero);
                }
                bool disposeSelf = false;
                lock (_recSync) {
                    sess.WorkerDone = true;
                    disposeSelf = sess.Abandoned;
                }
                if (disposeSelf) sess.DisposeResources();
            }
        });
        sess.Worker = t;
        t.IsBackground = true; t.SetApartmentState(ApartmentState.MTA); t.Start();
        return sess;
    }

    public static bool HasPendingRecStartUpdate() {
        PendingRecStart p = _pendingRecStart;
        if (p == null) return false;
        if (StdinClosed) return true;
        RecSession sess = p.Session;
        if (sess == null || sess.InitDone) return true;
        return ElapsedStopwatchMs(p.StartTick, Stopwatch.GetTimestamp()) >= WasapiStartupInitTimeoutMs;
    }

    public static bool AbortPendingStartIfMatching(long recGen, out int abortedSeqId, out string abortedError) {
        abortedSeqId = 0;
        abortedError = "";
        PendingRecStart pending = null;
        lock (_recSync) {
            PendingRecStart cur = _pendingRecStart;
            if (cur != null && (recGen <= 0L || cur.RecGen <= 0L || cur.RecGen == recGen)) {
                pending = cur;
                _pendingRecStart = null;
            }
        }
        if (pending == null) return false;
        StopRecStartWatchdog();
        RecSession sess = pending.Session;
        bool initDone = (sess != null && sess.InitDone);
        AbortPendingSession(sess, initDone);
        abortedSeqId = pending.SeqId;
        abortedError = (sess != null && !string.IsNullOrEmpty(sess.Err)) ? sess.Err : "mic_busy:wasapi_aborted";
        return true;
    }

    public static void BeginStartRecording(bool loopback, long recGen, int seqId, out bool abortedPrev, out int abortedSeqId, out string abortedError) {
        BeginStartRecording(loopback, recGen, seqId, 104, 0.0, out abortedPrev, out abortedSeqId, out abortedError);
    }

    public static void BeginStartRecording(bool loopback, long recGen, int seqId, int silencePeakThreshold, out bool abortedPrev, out int abortedSeqId, out string abortedError) {
        BeginStartRecording(loopback, recGen, seqId, silencePeakThreshold, 0.0, out abortedPrev, out abortedSeqId, out abortedError);
    }

    public static void BeginStartRecording(bool loopback, long recGen, int seqId, int silencePeakThreshold, double maxDurationSec, out bool abortedPrev, out int abortedSeqId, out string abortedError) {
        abortedPrev = AbortPendingStartIfMatching(0L, out abortedSeqId, out abortedError);
        int dummyBytes; string dummyErr;
        StopRecording(0L, out dummyBytes, out dummyErr, false);
        ReleaseStoppedRecording(0L);
        RecSession sess = LaunchWasapiRecSession(loopback, recGen, silencePeakThreshold, maxDurationSec);
        PendingRecStart pending = new PendingRecStart {
            Session = sess,
            SeqId = seqId,
            RecGen = recGen,
            StartTick = Stopwatch.GetTimestamp()
        };
        lock (_recSync) {
            _pendingRecStart = pending;
        }
        ArmRecStartWatchdog();
    }

    public static bool TryCompletePendingStart(out int seqId, out bool ok, out string error) {
        int unusedReopenCount;
        return TryCompletePendingStart(out seqId, out ok, out error, out unusedReopenCount);
    }

    public static bool TryCompletePendingStart(out int seqId, out bool ok, out string error, out int startupReopenCount) {
        seqId = 0;
        ok = false;
        error = "";
        startupReopenCount = 0;
        PendingRecStart pending = _pendingRecStart;
        if (pending == null) return false;
        RecSession sess = pending.Session;
        bool initDone = (sess == null || sess.InitDone);
        bool waitAborted = StdinClosed;
        bool timedOut = (!initDone && !waitAborted) && (ElapsedStopwatchMs(pending.StartTick, Stopwatch.GetTimestamp()) >= WasapiStartupInitTimeoutMs);
        if (!initDone && !waitAborted && !timedOut) return false;

        lock (_recSync) {
            if (!object.ReferenceEquals(_pendingRecStart, pending)) return false;
            _pendingRecStart = null;
        }
        StopRecStartWatchdog();
        seqId = pending.SeqId;

        if (initDone && sess != null && sess.InitOk && !waitAborted && !StdinClosed) {
            lock (_recSync) {
                if (sess.InitEvt != null) { try { sess.InitEvt.Dispose(); } catch { } sess.InitEvt = null; }
                _recSess = sess;
            }
            ok = true;
            error = "";
            startupReopenCount = sess.StartupReopenCount;
            return true;
        }

        AbortPendingSession(sess, initDone);
        startupReopenCount = (sess != null) ? sess.StartupReopenCount : 0;
        if (timedOut) {
            error = "mic_busy:wasapi_init_timeout";
        } else if (waitAborted && (sess == null || string.IsNullOrEmpty(sess.Err))) {
            error = "mic_busy:wasapi_aborted";
        } else {
            error = (sess == null || string.IsNullOrEmpty(sess.Err)) ? "mic_busy:wasapi_init_failed" : sess.Err;
        }
        ok = false;
        return true;
    }

    public static byte[] StopRecording(out string error) {
        int dummyBytes;
        return StopRecording(0L, out dummyBytes, out error, true);
    }

    public static byte[] StopRecording(out int pcmBytes, out string error) {
        return StopRecording(0L, out pcmBytes, out error, true);
    }

    private static void StoreStoppedRecSlot(long recGen, byte[] wavBytes, int pcmBytes, string err) {
        lock (_recSync) {
            if (recGen > 0L && _recSess == null) {
                _stoppedRecSlot = new StoppedRecSlot {
                    RecGen = recGen,
                    WavBytes = wavBytes ?? new byte[0],
                    PcmBytes = pcmBytes,
                    Err = err ?? ""
                };
            } else {
                _stoppedRecSlot = null;
            }
        }
    }

    public static byte[] StopRecording(long recGen, out int pcmBytes, out string error, bool retainSlot = true) {
        int unusedAbortedSeq; string unusedAbortedErr;
        AbortPendingStartIfMatching(recGen, out unusedAbortedSeq, out unusedAbortedErr);
        RecSession sess;
        StoppedRecSlot cached = null;
        lock (_recSync) {
            sess = _recSess;
            if (sess != null && recGen > 0L && sess.RecGen > 0L && sess.RecGen != recGen) {
                sess = null;
            } else {
                _recSess = null;
                if (sess == null) {
                    if (retainSlot && recGen > 0L && _stoppedRecSlot != null && _stoppedRecSlot.RecGen == recGen) {
                        cached = _stoppedRecSlot;
                    } else if (!retainSlot) {
                        if (recGen <= 0L || (_stoppedRecSlot != null && _stoppedRecSlot.RecGen == recGen)) {
                            _stoppedRecSlot = null;
                        }
                    }
                } else {
                    _stoppedRecSlot = null;
                }
            }
        }
        if (cached != null) {
            pcmBytes = cached.PcmBytes;
            error = cached.Err ?? "";
            return cached.WavBytes ?? new byte[0];
        }
        pcmBytes = 0; error = "";
        if (sess == null || sess.Worker == null) { error = "not_recording"; return new byte[0]; }
        long activeGen = (sess.RecGen > 0L) ? sess.RecGen : recGen;
        sess.Run = false;
        try { if (sess.StopEvt != null) sess.StopEvt.Set(); } catch { }
        bool joined = false;
        try { joined = sess.Worker.Join(2500); } catch { }
        bool workerDone = joined;
        if (!workerDone) {
            lock (_recSync) {
                if (sess.WorkerDone) workerDone = true;
                else sess.Abandoned = true;
            }
        }
        if (!workerDone) {
            error = string.IsNullOrEmpty(sess.Err) ? "wasapi_stop_timeout" : sess.Err;
            if (retainSlot && activeGen > 0L) StoreStoppedRecSlot(activeGen, new byte[0], 0, error);
            return new byte[0];
        }
        if (!retainSlot) {
            sess.DisposeResources();
            ReleaseStoppedRecording(recGen > 0L ? recGen : 0L);
            error = "";
            return new byte[0];
        }
        byte[] raw = new byte[0];
        if (sess.Pcm != null) { try { raw = sess.Pcm.ToArray(); } catch { } }
        sess.DisposeResources();
        int evenLen = raw.Length - (raw.Length % 2);
        pcmBytes = evenLen;
        if (evenLen < 2) {
            error = string.IsNullOrEmpty(sess.Err) ? "wasapi_zero_packets" : sess.Err;
            if (retainSlot && activeGen > 0L) StoreStoppedRecSlot(activeGen, new byte[0], 0, error);
            return new byte[0];
        }
        error = sess.Err ?? "";
        byte[] wav = BuildPcm16MonoWav(raw, evenLen, 16000);
        if (retainSlot && activeGen > 0L) StoreStoppedRecSlot(activeGen, wav, evenLen, error);
        return wav;
    }
}
