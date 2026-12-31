using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Imaging;
using System.Globalization;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;

public static partial class VoiceWinShim {
    private static bool BytesEqual(byte[] a, byte[] b) {
        if (ReferenceEquals(a, b)) return true;
        if (a == null || b == null || a.Length != b.Length) return false;
        for (int i = 0; i < a.Length; i++) {
            if (a[i] != b[i]) return false;
        }
        return true;
    }

    public static void RunStoppedRecSlotSelfCheck() {
        try {
            ReleaseStoppedRecording(0L);
            byte[] pcm1 = new byte[320];
            for (int i = 0; i < pcm1.Length; i += 2) { pcm1[i] = 0x34; pcm1[i + 1] = 0x12; }
            byte[] wav1 = BuildPcm16MonoWav(pcm1, pcm1.Length, 16000);
            StoreStoppedRecSlot(101L, wav1, pcm1.Length, "");

            // 1. Idempotent retry returns identical WAV bytes for matching rec_gen
            int pb1 = 0, pb2 = 0; string err1 = "", err2 = "";
            byte[] r1 = StopRecording(101L, out pb1, out err1, true);
            byte[] r2 = StopRecording(101L, out pb2, out err2, true);
            if (r1 == null || r1.Length != wav1.Length || pb1 != pcm1.Length || !string.IsNullOrEmpty(err1))
                throw new InvalidOperationException("StoppedRecSlot retry 1 mismatch");
            if (r2 == null || r2.Length != wav1.Length || pb2 != pcm1.Length || !string.IsNullOrEmpty(err2))
                throw new InvalidOperationException("StoppedRecSlot retry 2 mismatch");

            // 2. Mismatched rec_gen never leaks previous slot
            int pbWrong = 0; string errWrong = "";
            byte[] rWrong = StopRecording(999L, out pbWrong, out errWrong, true);
            if (rWrong.Length != 0 || errWrong != "not_recording")
                throw new InvalidOperationException("StoppedRecSlot mismatched rec_gen leaked audio");

            // 3. Mismatched ReleaseStoppedRecording does not evict slot 101
            ReleaseStoppedRecording(999L);
            int pbStill = 0; string errStill = "";
            byte[] rStill = StopRecording(101L, out pbStill, out errStill, true);
            if (rStill.Length != wav1.Length)
                throw new InvalidOperationException("StoppedRecSlot wrong-gen release evicted active slot");

            // 4. Matching ReleaseStoppedRecording frees slot 101
            ReleaseStoppedRecording(101L);
            int pbGone = 0; string errGone = "";
            byte[] rGone = StopRecording(101L, out pbGone, out errGone, true);
            if (rGone.Length != 0 || errGone != "not_recording")
                throw new InvalidOperationException("StoppedRecSlot release failed to evict slot");

            // 5. Overwriting slot with newer generation drops old generation cleanly
            byte[] pcm2 = new byte[160];
            byte[] wav2 = BuildPcm16MonoWav(pcm2, pcm2.Length, 16000);
            StoreStoppedRecSlot(102L, wav1, pcm1.Length, "");
            StoreStoppedRecSlot(103L, wav2, pcm2.Length, "");
            int pbOld = 0, pbNew = 0; string errOld = "", errNew = "";
            byte[] rOld = StopRecording(102L, out pbOld, out errOld, true);
            byte[] rNew = StopRecording(103L, out pbNew, out errNew, true);
            if (rOld.Length != 0 || errOld != "not_recording")
                throw new InvalidOperationException("StoppedRecSlot overwrite kept old gen");
            if (rNew.Length != wav2.Length || pbNew != pcm2.Length)
                throw new InvalidOperationException("StoppedRecSlot overwrite corrupted new gen");

            // 6. CancelRecording / discard clears single slot immediately
            CancelRecording(103L);
            int pbCan = 0; string errCan = "";
            byte[] rCan = StopRecording(103L, out pbCan, out errCan, true);
            if (rCan.Length != 0 || errCan != "not_recording")
                throw new InvalidOperationException("StoppedRecSlot cancel failed to clear slot");

            // 7. Mismatched rec_gen StopRecording / CancelRecording never touches an active newer RecSession
            RecSession guardSess = new RecSession { RecGen = 200L, Run = true };
            try {
                lock (_recSync) { _recSess = guardSess; }
                CancelRecording(199L);
                int pbMis = 0; string errMis = "";
                byte[] rMis = StopRecording(199L, out pbMis, out errMis, true);
                if (rMis.Length != 0 || errMis != "not_recording")
                    throw new InvalidOperationException("Mismatched StopRecording returned unexpected audio");
                lock (_recSync) {
                    if (!object.ReferenceEquals(_recSess, guardSess) || !guardSess.Run)
                        throw new InvalidOperationException("Mismatched rec_gen touched active RecSession");
                }
            } finally {
                lock (_recSync) {
                    if (object.ReferenceEquals(_recSess, guardSess)) _recSess = null;
                }
            }
        } finally {
            ReleaseStoppedRecording(0L);
        }
    }

    public static void RunPendingRecStartSelfCheck() {
        PendingRecStart prevPending;
        RecSession prevSess;
        lock (_recSync) {
            prevPending = _pendingRecStart;
            prevSess = _recSess;
            _pendingRecStart = null;
            _recSess = null;
        }
        try {
            // 1. In-flight pending start: not ready yet, mismatched rec_gen cancel is ignored, matching rec_gen aborts
            RecSession s1 = new RecSession { RecGen = 301L, Run = true, InitDone = false, InitOk = false };
            lock (_recSync) {
                _pendingRecStart = new PendingRecStart { Session = s1, SeqId = 777, RecGen = 301L, StartTick = Stopwatch.GetTimestamp() };
            }
            if (HasPendingRecStartUpdate())
                throw new InvalidOperationException("PendingRecStart check 1a: in-flight start reported ready");
            int cSeq; bool cOk; string cErr;
            if (TryCompletePendingStart(out cSeq, out cOk, out cErr))
                throw new InvalidOperationException("PendingRecStart check 1b: in-flight start completed prematurely");
            int aSeq; string aErr;
            if (AbortPendingStartIfMatching(300L, out aSeq, out aErr) || !s1.Run)
                throw new InvalidOperationException("PendingRecStart check 1c: mismatched rec_gen aborted pending start");
            if (!AbortPendingStartIfMatching(301L, out aSeq, out aErr) || aSeq != 777 || aErr != "mic_busy:wasapi_aborted" || s1.Run || _pendingRecStart != null)
                throw new InvalidOperationException("PendingRecStart check 1d: matching rec_gen abort mismatch");

            // 2. Successful init completion promotes session to _recSess
            RecSession s2 = new RecSession { RecGen = 302L, Run = true, InitOk = true, InitDone = true };
            lock (_recSync) {
                _pendingRecStart = new PendingRecStart { Session = s2, SeqId = 778, RecGen = 302L, StartTick = Stopwatch.GetTimestamp() };
            }
            if (!HasPendingRecStartUpdate())
                throw new InvalidOperationException("PendingRecStart check 2a: completed init not reported ready");
            if (!TryCompletePendingStart(out cSeq, out cOk, out cErr) || cSeq != 778 || !cOk || !string.IsNullOrEmpty(cErr) || !object.ReferenceEquals(_recSess, s2) || _pendingRecStart != null)
                throw new InvalidOperationException("PendingRecStart check 2b: successful completion failed to promote _recSess");
            lock (_recSync) { _recSess = null; }

            // 3. Failed init returns exact error without setting _recSess
            RecSession s3 = new RecSession { RecGen = 303L, Run = true, InitOk = false, InitDone = true, Err = "mic_busy:wasapi_startup_no_frames" };
            lock (_recSync) {
                _pendingRecStart = new PendingRecStart { Session = s3, SeqId = 779, RecGen = 303L, StartTick = Stopwatch.GetTimestamp() };
            }
            if (!TryCompletePendingStart(out cSeq, out cOk, out cErr) || cSeq != 779 || cOk || cErr != "mic_busy:wasapi_startup_no_frames" || _recSess != null || _pendingRecStart != null)
                throw new InvalidOperationException("PendingRecStart check 3: failed init error mismatch");

            // 4. Outer 7000ms init timeout aborts hung startup and reports wasapi_init_timeout
            RecSession s4 = new RecSession { RecGen = 304L, Run = true, InitOk = false, InitDone = false };
            long expiredTick = Stopwatch.GetTimestamp() - (long)(Stopwatch.Frequency * 8.0);
            lock (_recSync) {
                _pendingRecStart = new PendingRecStart { Session = s4, SeqId = 780, RecGen = 304L, StartTick = expiredTick };
            }
            if (!HasPendingRecStartUpdate())
                throw new InvalidOperationException("PendingRecStart check 4a: timed-out start not reported ready");
            if (!TryCompletePendingStart(out cSeq, out cOk, out cErr) || cSeq != 780 || cOk || cErr != "mic_busy:wasapi_init_timeout" || s4.Run || _recSess != null || _pendingRecStart != null)
                throw new InvalidOperationException("PendingRecStart check 4b: timeout completion mismatch");

            // 5. 4-arg overload forwards StartupReopenCount on both success and failure
            int cReopen;
            RecSession s5 = new RecSession { RecGen = 305L, Run = true, InitOk = true, InitDone = true, StartupReopenCount = 1 };
            lock (_recSync) {
                _pendingRecStart = new PendingRecStart { Session = s5, SeqId = 781, RecGen = 305L, StartTick = Stopwatch.GetTimestamp() };
            }
            if (!TryCompletePendingStart(out cSeq, out cOk, out cErr, out cReopen) || cSeq != 781 || !cOk || cReopen != 1)
                throw new InvalidOperationException("PendingRecStart check 5a: success startup_reopen_count mismatch");
            lock (_recSync) { _recSess = null; }

            RecSession s6 = new RecSession { RecGen = 306L, Run = true, InitOk = false, InitDone = true, Err = "mic_busy:wasapi_startup_no_frames", StartupReopenCount = 1 };
            lock (_recSync) {
                _pendingRecStart = new PendingRecStart { Session = s6, SeqId = 782, RecGen = 306L, StartTick = Stopwatch.GetTimestamp() };
            }
            if (!TryCompletePendingStart(out cSeq, out cOk, out cErr, out cReopen) || cSeq != 782 || cOk || cErr != "mic_busy:wasapi_startup_no_frames" || cReopen != 1)
                throw new InvalidOperationException("PendingRecStart check 5b: failure startup_reopen_count mismatch");
        } finally {
            StopRecStartWatchdog();
            lock (_recSync) {
                _pendingRecStart = prevPending;
                _recSess = prevSess;
            }
        }
    }

    public static void RunWasapiStartupReopenSelfCheck() {
        // 1. Valid 0-frame active-endpoint timeout triggers reopen at threshold >= 1650ms
        if (!ShouldWasapiStartupReopen(false, false, 0, false, 0L, true, 0, 1650L))
            throw new InvalidOperationException("WasapiStartupReopen: expected true at exact 1650ms threshold");
        if (!ShouldWasapiStartupReopen(false, false, 0, false, 0L, true, 0, 4200L))
            throw new InvalidOperationException("WasapiStartupReopen: expected true with 4200ms remaining");

        // 2. Budget below 1650ms rejects reopen
        if (ShouldWasapiStartupReopen(false, false, 0, false, 0L, true, 0, 1649L))
            throw new InvalidOperationException("WasapiStartupReopen: expected false at 1649ms remaining");
        if (ShouldWasapiStartupReopen(false, false, 0, false, 0L, true, 0, 0L))
            throw new InvalidOperationException("WasapiStartupReopen: expected false at 0ms remaining");

        // 3. Reopen cap (max 1) rejects second reopen
        if (ShouldWasapiStartupReopen(false, false, 0, false, 0L, true, 1, 4000L))
            throw new InvalidOperationException("WasapiStartupReopen: expected false when reopensDone == 1");

        // 4. Loopback, aborted, non-zero PCM, inactive endpoint, missing device id all reject reopen
        if (ShouldWasapiStartupReopen(true, false, 0, false, 0L, true, 0, 4000L))
            throw new InvalidOperationException("WasapiStartupReopen: expected false for loopback");
        if (ShouldWasapiStartupReopen(false, true, 0, false, 0L, true, 0, 4000L))
            throw new InvalidOperationException("WasapiStartupReopen: expected false when aborted");
        if (ShouldWasapiStartupReopen(false, false, 0, true, 0L, true, 0, 4000L))
            throw new InvalidOperationException("WasapiStartupReopen: expected false when endpointInactive");
        if (ShouldWasapiStartupReopen(false, false, 0, false, 320L, true, 0, 4000L))
            throw new InvalidOperationException("WasapiStartupReopen: expected false when pcmBytes > 0");
        if (ShouldWasapiStartupReopen(false, false, 0, false, 0L, false, 0, 4000L))
            throw new InvalidOperationException("WasapiStartupReopen: expected false when initialDeviceId missing");

        // 5. Any negative HRESULT rejects reopen (invalidated, device in use, access denied, not found)
        int[] badHrs = new int[] {
            unchecked((int)0x88890004),
            unchecked((int)0x8889000A),
            unchecked((int)0x80070005),
            unchecked((int)0x80070490)
        };
        foreach (int bhr in badHrs) {
            if (ShouldWasapiStartupReopen(false, false, bhr, false, 0L, true, 0, 4000L))
                throw new InvalidOperationException("WasapiStartupReopen: expected false for failHr");
        }

        // 6. Remaining startup budget calculation clamps cleanly at >= 0
        long swFreq = Stopwatch.Frequency;
        long baseTick = 10000L;
        if (ComputeWasapiStartupRemainingMs(baseTick, baseTick) != 6000L)
            throw new InvalidOperationException("WasapiStartupReopen: remaining at t=0 mismatch");
        long rem1800 = ComputeWasapiStartupRemainingMs(baseTick, baseTick + (long)(swFreq * 1.8));
        if (rem1800 < 4195L || rem1800 > 4205L)
            throw new InvalidOperationException("WasapiStartupReopen: remaining at t=1800ms mismatch");
        if (ComputeWasapiStartupRemainingMs(baseTick, baseTick + swFreq * 6L) != 0L)
            throw new InvalidOperationException("WasapiStartupReopen: remaining at t=6000ms must clamp to 0");
        if (ComputeWasapiStartupRemainingMs(baseTick, baseTick + swFreq * 9L) != 0L)
            throw new InvalidOperationException("WasapiStartupReopen: remaining past budget must clamp to 0");

        // 7. Post-backoff recheck aborts reopen when initial endpoint turned inactive during backoff
        string postErr;
        if (!ShouldProceedWasapiStartupReopenAfterBackoff(false, true, out postErr) || !string.IsNullOrEmpty(postErr))
            throw new InvalidOperationException("WasapiStartupReopen: active endpoint after backoff must proceed");
        if (ShouldProceedWasapiStartupReopenAfterBackoff(false, false, out postErr) || postErr != "no_mic:wasapi_endpoint_inactive")
            throw new InvalidOperationException("WasapiStartupReopen: inactive endpoint after backoff must abort with endpoint_inactive");
        if (ShouldProceedWasapiStartupReopenAfterBackoff(true, true, out postErr) || postErr != "mic_busy:wasapi_aborted")
            throw new InvalidOperationException("WasapiStartupReopen: aborted after backoff (active) must return wasapi_aborted");
        if (ShouldProceedWasapiStartupReopenAfterBackoff(true, false, out postErr) || postErr != "mic_busy:wasapi_aborted")
            throw new InvalidOperationException("WasapiStartupReopen: aborted after backoff (inactive) must return wasapi_aborted");
    }

    private sealed class MemClipStore : IClipStore {
        public uint Seq = 10u;
        public bool Hung = false;
        public bool OwnedBySelf = false;
        public int FailNextOpens = 0;
        public bool FailNextEmpty = false;
        public bool FailNextSet = false;
        public int OversizeFmt = 0;
        public bool ThrowOnRead = false;
        public Action OnOpen = null;
        public Action OnClose = null;
        public Action OnRead = null;
        public Action OnEmpty = null;
        public readonly Dictionary<uint, byte[]> Formats = new Dictionary<uint, byte[]>();
        public uint SequenceNumber { get { return Seq; } }
        public uint FormatExcludeMonitor { get { return 0xC101u; } }
        public uint FormatCanHistory { get { return 0xC102u; } }
        public uint FormatCanCloud { get { return 0xC103u; } }
        public uint FormatViewerIgnore { get { return 0xC104u; } }
        public uint FormatViewerIgnoreSpaced { get { return 0xC108u; } }
        public uint FormatAviTransient { get { return 0xC109u; } }
        public uint FormatAviRestored { get { return 0xC10Au; } }
        public uint FormatPng { get { return 0xC105u; } }
        public uint FormatHtml { get { return 0xC106u; } }
        public uint FormatRtf { get { return 0xC107u; } }
        public bool IsOwnerHung() { return Hung; }
        public bool IsOwnedBySelf() { return OwnedBySelf; }
        public bool Open() { if (FailNextOpens > 0) { FailNextOpens--; return false; } if (OnOpen != null) OnOpen(); return true; }
        public void Close() { if (OnClose != null) OnClose(); }
        public bool IsEmptyWhenOpen() { return Formats.Count == 0; }
        public bool HasFormatWhenOpen(uint fmt) { return Formats.ContainsKey(fmt); }
        public ClipReadStatus ReadFormatBytesWhenOpen(uint fmt, int maxBytes, out byte[] data) {
            data = null;
            if (OnRead != null) OnRead();
            if (ThrowOnRead) throw new InvalidOperationException("simulated_read_fault");
            if ((uint)OversizeFmt == fmt) return ClipReadStatus.Oversize;
            byte[] src;
            if (!Formats.TryGetValue(fmt, out src) || src == null) return ClipReadStatus.Missing;
            if (src.Length > maxBytes) return ClipReadStatus.Oversize;
            data = new byte[src.Length];
            Buffer.BlockCopy(src, 0, data, 0, src.Length);
            return ClipReadStatus.Ok;
        }
        public bool EmptyWhenOpen() {
            if (FailNextEmpty) { FailNextEmpty = false; return false; }
            if (OnEmpty != null) OnEmpty();
            Formats.Clear();
            OwnedBySelf = true;
            Seq++;
            return true;
        }
        public bool SetFormatBytesWhenOpen(uint fmt, byte[] data) {
            if (FailNextSet) { FailNextSet = false; return false; }
            byte[] cp = new byte[data.Length];
            Buffer.BlockCopy(data, 0, cp, 0, data.Length);
            Formats[fmt] = cp;
            return true;
        }
        public void SimulateUserCopy(uint fmt, byte[] data) {
            Formats.Clear();
            SetFormatBytesWhenOpen(fmt, data);
            OwnedBySelf = false;
            Seq++;
        }
    }

    public static void RunClipStateSelfCheck() {
        if (MaxClipSnapshotBytes != 10 * 1024 * 1024) throw new InvalidOperationException("MaxClipSnapshotBytes expected 10MiB");
        MemClipStore mem = new MemClipStore();
        ClipGuardState st = new ClipGuardState();
        int armed = 0, retried = 0, stopped = 0;
        Action armFn = () => { armed++; };
        Action retryFn = () => { retried++; };
        Action stopFn = () => { stopped++; };
        byte[] png0 = new byte[] { 0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A };
        mem.Formats[mem.FormatPng] = png0;
        mem.Formats[CF_UNICODETEXT] = EncodeUnicodeClipBytes("orig_caption");

        // 1. Rapid-fire #1 + #2 (and transient lock retry during flush) preserves original PNG + text;
        // transient write does NOT auto-arm timer until explicit ArmPendingClipRestoreCore().
        if (!WriteClipTextCore(st, mem, "voice_one", true, stopFn)) throw new InvalidOperationException("step1 write failed");
        if (armed != 0) throw new InvalidOperationException("step1 transient write must not auto-arm timer");
        if (!IsCurrentTransientClipOwnedCore(st, mem)) throw new InvalidOperationException("step1 transient ownership missing");
        ArmPendingClipRestoreCore(st, armFn);
        if (armed != 1) throw new InvalidOperationException("step1 explicit arm failed");
        if (!st.RestorePending || !mem.Formats.ContainsKey(mem.FormatExcludeMonitor) || !mem.Formats.ContainsKey(mem.FormatCanHistory) || !mem.Formats.ContainsKey(mem.FormatAviTransient)) throw new InvalidOperationException("step1 markers missing");
        if (BitConverter.ToInt32(mem.Formats[mem.FormatCanHistory], 0) != 0) throw new InvalidOperationException("step1 DWORD 0 invalid");
        mem.FailNextOpens = 1;
        if (WriteClipTextCore(st, mem, "voice_two", true, stopFn)) throw new InvalidOperationException("step2 lock simulation failed");
        if (!WriteClipTextCore(st, mem, "voice_two", true, stopFn)) throw new InvalidOperationException("step2 retry failed");
        if (armed != 1) throw new InvalidOperationException("step2 transient write auto-armed timer");
        ArmPendingClipRestoreCore(st, armFn);
        if (armed != 2) throw new InvalidOperationException("step2 explicit arm failed");
        if (DecodeUnicodeClipBytes(mem.Formats[CF_UNICODETEXT]) != "voice_two") throw new InvalidOperationException("step2 text mismatch");
        mem.FailNextOpens = 2;
        FlushClipRestoreCore(st, mem, retryFn, stopFn);
        if (!st.RestorePending || retried != 1) throw new InvalidOperationException("step2 flush lock retry 1 failed");
        FlushClipRestoreCore(st, mem, retryFn, stopFn);
        if (!st.RestorePending || retried != 2) throw new InvalidOperationException("step2 flush lock retry 2 failed");
        FlushClipRestoreCore(st, mem, retryFn, stopFn);
        if (st.RestorePending || st.SavedClip != null || !mem.Formats.ContainsKey(mem.FormatPng) || mem.Formats[mem.FormatPng].Length != png0.Length) throw new InvalidOperationException("step2 PNG not restored");
        if (DecodeUnicodeClipBytes(mem.Formats[CF_UNICODETEXT]) != "orig_caption") throw new InvalidOperationException("step2 text not restored");
        if (!mem.Formats.ContainsKey(mem.FormatAviRestored)) throw new InvalidOperationException("step2 AviRestored marker missing");

        // 1b. Subsequent dictation after a previous restore still re-snapshots restored ordinary content (not mistaken for password!)
        if (!WriteClipTextCore(st, mem, "voice_after_restore", true, stopFn)) throw new InvalidOperationException("step2b write failed");
        FlushClipRestoreCore(st, mem, null, stopFn);
        if (st.SavedClip != null || !mem.Formats.ContainsKey(mem.FormatPng) || DecodeUnicodeClipBytes(mem.Formats[CF_UNICODETEXT]) != "orig_caption") throw new InvalidOperationException("step2b ordinary restored clip clobbered");

        // 1b2. Composite PNG + RTF + plain text: back-to-back within restore window, post-window re-paste, and user copy after #2 never clobbered
        byte[] rtf0 = Encoding.ASCII.GetBytes("{\\rtf1\\ansi{\\b rich_clip}}");
        mem.Formats.Clear();
        mem.Formats[mem.FormatPng] = png0;
        mem.Formats[mem.FormatRtf] = rtf0;
        mem.Formats[CF_UNICODETEXT] = EncodeUnicodeClipBytes("orig_rtf_plain");
        mem.OwnedBySelf = false;
        mem.Seq++;
        if (!WriteClipTextCore(st, mem, "voice_rtf_1", true, stopFn)) throw new InvalidOperationException("step2b2 rtf #1 failed");
        ArmPendingClipRestoreCore(st, armFn);
        if (!WriteClipTextCore(st, mem, "voice_rtf_2", true, stopFn)) throw new InvalidOperationException("step2b2 rtf #2 rapid-fire failed");
        ArmPendingClipRestoreCore(st, armFn);
        FlushClipRestoreCore(st, mem, null, stopFn);
        if (st.RestorePending || st.SavedClip != null || !mem.Formats.ContainsKey(mem.FormatPng) || !BytesEqual(mem.Formats[mem.FormatPng], png0) || !mem.Formats.ContainsKey(mem.FormatRtf) || !BytesEqual(mem.Formats[mem.FormatRtf], rtf0) || DecodeUnicodeClipBytes(mem.Formats[CF_UNICODETEXT]) != "orig_rtf_plain")
            throw new InvalidOperationException("step2b2 PNG+RTF+text not restored after back-to-back pastes");
        // Post-window paste #3 re-snapshots and restores exact PNG+RTF+text
        if (!WriteClipTextCore(st, mem, "voice_rtf_3", true, stopFn)) throw new InvalidOperationException("step2b2 rtf #3 post-window failed");
        ArmPendingClipRestoreCore(st, armFn);
        FlushClipRestoreCore(st, mem, null, stopFn);
        if (st.RestorePending || st.SavedClip != null || !mem.Formats.ContainsKey(mem.FormatPng) || !BytesEqual(mem.Formats[mem.FormatPng], png0) || !mem.Formats.ContainsKey(mem.FormatRtf) || !BytesEqual(mem.Formats[mem.FormatRtf], rtf0) || DecodeUnicodeClipBytes(mem.Formats[CF_UNICODETEXT]) != "orig_rtf_plain")
            throw new InvalidOperationException("step2b2 PNG+RTF+text not restored after post-window paste #3");
        // User manual copy after #2 write -> flush must NOT overwrite fresh user copy
        if (!WriteClipTextCore(st, mem, "voice_rtf_4a", true, stopFn)) throw new InvalidOperationException("step2b2 rtf #4a failed");
        if (!WriteClipTextCore(st, mem, "voice_rtf_4b", true, stopFn)) throw new InvalidOperationException("step2b2 rtf #4b failed");
        mem.SimulateUserCopy(CF_UNICODETEXT, EncodeUnicodeClipBytes("user_copy_after_second_write"));
        FlushClipRestoreCore(st, mem, null, stopFn);
        if (st.RestorePending || st.SavedClip != null || DecodeUnicodeClipBytes(mem.Formats[CF_UNICODETEXT]) != "user_copy_after_second_write" || mem.Formats.ContainsKey(mem.FormatRtf) || mem.Formats.ContainsKey(mem.FormatPng))
            throw new InvalidOperationException("step2b2 flush clobbered fresh user copy after #2 write");

        // 1c. CF_DIBV5 + synthesized CF_DIB coexistence captures only CF_DIBV5 (never double-counts bitmap quota), and falls back to CF_DIB alone
        byte[] dibV5Sample = new byte[] { 0x7C, 0x00, 0x00, 0x00, 0xAA, 0xBB };
        byte[] dibLegacySample = new byte[] { 0x28, 0x00, 0x00, 0x00, 0xCC, 0xDD };
        mem.Formats.Clear();
        mem.Formats[CF_DIBV5] = dibV5Sample;
        mem.Formats[CF_DIB] = dibLegacySample;
        mem.Seq++;
        if (!WriteClipTextCore(st, mem, "voice_dibv5", true, stopFn)) throw new InvalidOperationException("step2c dibv5 write failed");
        if (st.SavedClip == null || st.SavedClip.Entries == null || st.SavedClip.Entries.Count != 1 || st.SavedClip.Entries[0].Format != CF_DIBV5)
            throw new InvalidOperationException("step2c expected exclusive CF_DIBV5 capture without CF_DIB duplication");
        FlushClipRestoreCore(st, mem, null, stopFn);
        if (st.SavedClip != null || !mem.Formats.ContainsKey(CF_DIBV5) || mem.Formats.ContainsKey(CF_DIB))
            throw new InvalidOperationException("step2c CF_DIBV5 restore state mismatch");
        mem.Formats.Clear();
        mem.Formats[CF_DIB] = dibLegacySample;
        mem.Seq++;
        if (!WriteClipTextCore(st, mem, "voice_dib_only", true, stopFn)) throw new InvalidOperationException("step2d dib fallback write failed");
        FlushClipRestoreCore(st, mem, null, stopFn);
        if (st.SavedClip != null || !mem.Formats.ContainsKey(CF_DIB))
            throw new InvalidOperationException("step2d CF_DIB fallback restore failed");
        mem.Formats.Clear();
        mem.Formats[mem.FormatPng] = png0;
        mem.Formats[CF_UNICODETEXT] = EncodeUnicodeClipBytes("orig_caption");
        mem.Seq++;

        // 2. User manual Ctrl+C during restore window is detected by ownership check and never overwritten by timer OR subsequent #2
        WriteClipTextCore(st, mem, "voice_three", true, stopFn);
        if (!IsCurrentTransientClipOwnedCore(st, mem)) throw new InvalidOperationException("step3 expected transient ownership before user copy");
        mem.SimulateUserCopy(CF_UNICODETEXT, EncodeUnicodeClipBytes("user_manual_copy"));
        if (IsCurrentTransientClipOwnedCore(st, mem)) throw new InvalidOperationException("step3 ownership must fail after user copy");
        FlushClipRestoreCore(st, mem, null, stopFn);
        if (st.SavedClip != null || DecodeUnicodeClipBytes(mem.Formats[CF_UNICODETEXT]) != "user_manual_copy" || mem.Formats.ContainsKey(mem.FormatPng)) throw new InvalidOperationException("step3 clobbered user copy");

        WriteClipTextCore(st, mem, "voice_four_a", true, stopFn);
        mem.SimulateUserCopy(CF_UNICODETEXT, EncodeUnicodeClipBytes("user_copy_between_bursts"));
        WriteClipTextCore(st, mem, "voice_four_b", true, stopFn);
        FlushClipRestoreCore(st, mem, null, stopFn);
        if (st.SavedClip != null || DecodeUnicodeClipBytes(mem.Formats[CF_UNICODETEXT]) != "user_copy_between_bursts") throw new InvalidOperationException("step3b burst did not re-baseline user copy");

        // 3. Focus-drift persistent fallback cancels pending timer and omits exclusion markers
        mem.SimulateUserCopy(mem.FormatPng, png0);
        WriteClipTextCore(st, mem, "voice_five", true, stopFn);
        WriteClipTextCore(st, mem, "fallback_keep_me", false, stopFn);
        if (st.RestorePending || st.SavedClip != null || IsCurrentTransientClipOwnedCore(st, mem) || mem.Formats.ContainsKey(mem.FormatExcludeMonitor) || mem.Formats.ContainsKey(mem.FormatCanHistory) || mem.Formats.ContainsKey(mem.FormatAviTransient)) throw new InvalidOperationException("step4 fallback kept transient markers");
        FlushClipRestoreCore(st, mem, null, stopFn);
        if (DecodeUnicodeClipBytes(mem.Formats[CF_UNICODETEXT]) != "fallback_keep_me") throw new InvalidOperationException("step4 fallback wiped");

        // 4. Password manager markers (KeePass 'Clipboard Viewer Ignore', 'ClipboardViewerIgnore', external 'ExcludeClipboardContentFromMonitorProcessing') -> ClearOnly
        foreach (uint pwFmt in new uint[] { mem.FormatViewerIgnore, mem.FormatViewerIgnoreSpaced, mem.FormatExcludeMonitor }) {
            mem.Formats.Clear();
            mem.Formats[CF_UNICODETEXT] = EncodeUnicodeClipBytes("s3cr3t_pw");
            mem.Formats[pwFmt] = DwordZeroBytes;
            mem.Seq++;
            WriteClipTextCore(st, mem, "voice_six", true, stopFn);
            FlushClipRestoreCore(st, mem, null, stopFn);
            if (st.SavedClip != null || mem.Formats.Count != 0) throw new InvalidOperationException("step5 password secret not cleared for fmt " + pwFmt);
        }

        // 5. Oversize (>10MiB) or hung owner -> Unrestorable, keeps transient ownership for pre-paste check, does not arm restore, and #2 burst does not snapshot #1's transient text
        mem.Formats.Clear();
        mem.Formats[mem.FormatPng] = png0;
        mem.OversizeFmt = (int)mem.FormatPng;
        mem.Seq++;
        WriteClipTextCore(st, mem, "voice_seven", true, stopFn);
        mem.OversizeFmt = 0;
        if (st.RestorePending || st.SavedClip != null) throw new InvalidOperationException("step6 oversize armed restore");
        if (!IsCurrentTransientClipOwnedCore(st, mem)) throw new InvalidOperationException("step6 oversize lost transient ownership");
        int armedBeforeUnrestorable = armed;
        ArmPendingClipRestoreCore(st, armFn);
        if (armed != armedBeforeUnrestorable) throw new InvalidOperationException("step6 ArmPendingClipRestore armed on Unrestorable");
        WriteClipTextCore(st, mem, "voice_seven_b", true, stopFn);
        if (st.RestorePending || st.SavedClip != null) throw new InvalidOperationException("step6b burst after oversize armed restore");
        if (!IsCurrentTransientClipOwnedCore(st, mem)) throw new InvalidOperationException("step6b burst lost transient ownership");
        mem.SimulateUserCopy(CF_UNICODETEXT, EncodeUnicodeClipBytes("user_copy_after_oversize"));
        if (IsCurrentTransientClipOwnedCore(st, mem)) throw new InvalidOperationException("step6c Unrestorable ownership did not detect user copy");
        mem.Formats.Clear();
        mem.Formats[CF_UNICODETEXT] = EncodeUnicodeClipBytes("voice_seven_b");
        FlushClipRestoreCore(st, mem, null, stopFn);
        if (DecodeUnicodeClipBytes(mem.Formats[CF_UNICODETEXT]) != "voice_seven_b") throw new InvalidOperationException("step6 oversize wiped clipboard");

        mem.Formats.Clear();
        mem.Formats[CF_UNICODETEXT] = EncodeUnicodeClipBytes("from_hung_app");
        mem.Hung = true;
        mem.Seq++;
        WriteClipTextCore(st, mem, "voice_eight", true, stopFn);
        mem.Hung = false;
        if (st.RestorePending || st.SavedClip != null) throw new InvalidOperationException("step7 hung owner armed restore");
        if (!IsCurrentTransientClipOwnedCore(st, mem)) throw new InvalidOperationException("step7 hung owner lost transient ownership");

        // 6. Snapshot read exception -> voice-first: skips restore, still writes voice text; timer stopped only after EmptyWhenOpen succeeds
        mem.Formats.Clear();
        mem.Formats[CF_UNICODETEXT] = EncodeUnicodeClipBytes("faulty_source");
        mem.Seq++;
        int stoppedBeforeEmpty = stopped;
        bool stopCalledBeforeEmpty = false;
        mem.OnEmpty = () => { stopCalledBeforeEmpty = (stopped > stoppedBeforeEmpty); };
        mem.ThrowOnRead = true;
        bool wroteOnReadErr = WriteClipTextCore(st, mem, "voice_nine_priority", true, stopFn);
        mem.ThrowOnRead = false;
        mem.OnEmpty = null;
        if (!wroteOnReadErr) throw new InvalidOperationException("step8 read exception refused voice paste");
        if (stopCalledBeforeEmpty) throw new InvalidOperationException("step8 timer stopped before EmptyWhenOpen succeeded");
        if (stopped <= stoppedBeforeEmpty) throw new InvalidOperationException("step8 timer not stopped after EmptyWhenOpen succeeded");
        if (st.RestorePending || st.SavedClip != null) throw new InvalidOperationException("step8 read exception armed restore");
        if (DecodeUnicodeClipBytes(mem.Formats[CF_UNICODETEXT]) != "voice_nine_priority") throw new InvalidOperationException("step8 voice text not written");

        // 7. Monotonic deadline_ms guard prevents late clipboard overwrite before open and after slow delayed-render read
        long nowSw = Stopwatch.GetTimestamp();
        if (IsDeadlineExceeded(nowSw, 0)) throw new InvalidOperationException("step9 zero deadline should never expire");
        if (IsDeadlineExceeded(nowSw, 60000)) throw new InvalidOperationException("step9 future deadline should not expire");
        if (!IsDeadlineExceeded(nowSw - Stopwatch.Frequency, 500)) throw new InvalidOperationException("step9 past deadline should expire");
        mem.Formats.Clear();
        mem.Formats[CF_UNICODETEXT] = EncodeUnicodeClipBytes("user_intact_clip");
        mem.Seq++;
        bool emptyCalledOnDeadline = false;
        mem.OnEmpty = () => { emptyCalledOnDeadline = true; };
        if (WriteClipTextCore(st, mem, "late_transient", true, stopFn, () => true))
            throw new InvalidOperationException("step9 pre-expired transient write should abort");
        if (WriteClipTextCore(st, mem, "late_persistent", false, stopFn, () => true))
            throw new InvalidOperationException("step9 pre-expired persistent write should abort");
        bool slowExpired = false;
        mem.OnRead = () => { slowExpired = true; };
        if (WriteClipTextCore(st, mem, "late_after_slow_render", true, stopFn, () => slowExpired))
            throw new InvalidOperationException("step9 slow-render expired write should abort");
        mem.OnRead = null;
        mem.OnEmpty = null;
        if (emptyCalledOnDeadline) throw new InvalidOperationException("step9 expired write touched EmptyWhenOpen");
        if (st.RestorePending || st.SavedClip != null) throw new InvalidOperationException("step9 expired write armed restore");
        if (DecodeUnicodeClipBytes(mem.Formats[CF_UNICODETEXT]) != "user_intact_clip")
            throw new InvalidOperationException("step9 expired write clobbered user clipboard");

        // 8. Failed persistent or timed-out transient write must not cancel an active previous pending restore
        mem.SimulateUserCopy(CF_UNICODETEXT, EncodeUnicodeClipBytes("orig_before_fail_guard"));
        if (!WriteClipTextCore(st, mem, "voice_active_pending", true, stopFn))
            throw new InvalidOperationException("step10 setup transient write failed");
        int stoppedGuard0 = stopped;
        mem.FailNextOpens = 1;
        if (WriteClipTextCore(st, mem, "persist_open_fail", false, stopFn))
            throw new InvalidOperationException("step10 persistent open fail unexpectedly succeeded");
        if (!st.RestorePending || stopped != stoppedGuard0)
            throw new InvalidOperationException("step10 persistent open fail cancelled active restore");
        if (WriteClipTextCore(st, mem, "persist_deadline_fail", false, stopFn, () => true))
            throw new InvalidOperationException("step10 persistent deadline fail unexpectedly succeeded");
        if (!st.RestorePending || stopped != stoppedGuard0)
            throw new InvalidOperationException("step10 persistent deadline fail cancelled active restore");
        mem.FailNextEmpty = true;
        if (WriteClipTextCore(st, mem, "persist_empty_fail", false, stopFn))
            throw new InvalidOperationException("step10 persistent empty fail unexpectedly succeeded");
        if (!st.RestorePending || stopped != stoppedGuard0)
            throw new InvalidOperationException("step10 persistent empty fail cancelled active restore");
        bool expireOnSlowRead2 = false;
        mem.OnRead = () => { expireOnSlowRead2 = true; };
        if (WriteClipTextCore(st, mem, "transient_slow_fail", true, stopFn, () => expireOnSlowRead2))
            throw new InvalidOperationException("step10 transient slow-read deadline unexpectedly succeeded");
        mem.OnRead = null;
        if (!st.RestorePending || stopped != stoppedGuard0)
            throw new InvalidOperationException("step10 transient slow-read abort stopped active restore timer");
        // Post-write paste_deadline_exceeded path: immediate FlushClipRestoreCore restores original clipboard even before timer armed
        FlushClipRestoreCore(st, mem, null, stopFn);
        if (st.RestorePending || DecodeUnicodeClipBytes(mem.Formats[CF_UNICODETEXT]) != "orig_before_fail_guard")
            throw new InvalidOperationException("step10 immediate flush failed to restore original clip");

        // 9. Once EmptyWhenOpen succeeds, local write completes without leaving empty clipboard;
        // if SetFormatBytesWhenOpen fails after EmptyWhenOpen, restore snapshot in the same open lock.
        mem.SimulateUserCopy(CF_UNICODETEXT, EncodeUnicodeClipBytes("keep_on_post_empty_deadline"));
        bool expireDuringEmpty = false;
        mem.OnEmpty = () => { expireDuringEmpty = true; };
        if (!WriteClipTextCore(st, mem, "voice_commit_after_empty", true, stopFn, () => expireDuringEmpty))
            throw new InvalidOperationException("step11 post-EmptyWhenOpen deadline aborted and left empty clip");
        mem.OnEmpty = null;
        if (DecodeUnicodeClipBytes(mem.Formats[CF_UNICODETEXT]) != "voice_commit_after_empty")
            throw new InvalidOperationException("step11 voice text missing after EmptyWhenOpen commit");
        FlushClipRestoreCore(st, mem, null, stopFn);
        if (DecodeUnicodeClipBytes(mem.Formats[CF_UNICODETEXT]) != "keep_on_post_empty_deadline")
            throw new InvalidOperationException("step11 restore after post-empty commit failed");

        mem.SimulateUserCopy(CF_UNICODETEXT, EncodeUnicodeClipBytes("recover_on_set_fail"));
        mem.FailNextSet = true;
        if (WriteClipTextCore(st, mem, "voice_set_fail", true, stopFn))
            throw new InvalidOperationException("step11 SetFormatBytesWhenOpen failure unexpectedly succeeded");
        if (st.RestorePending || st.SavedClip != null)
            throw new InvalidOperationException("step11 set failure left stale pending state");
        if (DecodeUnicodeClipBytes(mem.Formats[CF_UNICODETEXT]) != "recover_on_set_fail")
            throw new InvalidOperationException("step11 set failure left clipboard empty instead of recovering snapshot");

        // 10. Owned-transient persistent downgrade rejects external clipboard changes (both pre-open and post-open TOCTOU)
        //     without calling EmptyWhenOpen or clobbering user copy, and succeeds while ownership is intact.
        uint dgIgnoredSeq;
        string dgReason;
        mem.SimulateUserCopy(CF_UNICODETEXT, EncodeUnicodeClipBytes("orig_before_dg"));
        if (!WriteClipTextCore(st, mem, "voice_dg_ok", true, stopFn))
            throw new InvalidOperationException("step12a setup transient write failed");
        if (!WriteClipTextCore(st, mem, "downgrade_owned_ok", false, stopFn, null, true, 0u, false, out dgIgnoredSeq, out dgReason) || dgReason != "")
            throw new InvalidOperationException("step12a owned persistent downgrade failed");
        if (st.RestorePending || st.SavedClip != null || DecodeUnicodeClipBytes(mem.Formats[CF_UNICODETEXT]) != "downgrade_owned_ok")
            throw new InvalidOperationException("step12a owned persistent downgrade state mismatch");

        mem.SimulateUserCopy(CF_UNICODETEXT, EncodeUnicodeClipBytes("orig_before_dg_lost"));
        if (!WriteClipTextCore(st, mem, "voice_dg_lost", true, stopFn))
            throw new InvalidOperationException("step12b setup transient write failed");
        mem.SimulateUserCopy(CF_UNICODETEXT, EncodeUnicodeClipBytes("user_copy_before_dg"));
        bool emptyOnLost1 = false;
        mem.OnEmpty = () => { emptyOnLost1 = true; };
        if (WriteClipTextCore(st, mem, "must_not_clobber_1", false, stopFn, null, true, 0u, false, out dgIgnoredSeq, out dgReason))
            throw new InvalidOperationException("step12b lost-ownership downgrade unexpectedly succeeded");
        mem.OnEmpty = null;
        if (dgReason != "clipboard_changed" || emptyOnLost1 || st.RestorePending || st.SavedClip != null)
            throw new InvalidOperationException("step12b lost-ownership downgrade state mismatch");
        if (DecodeUnicodeClipBytes(mem.Formats[CF_UNICODETEXT]) != "user_copy_before_dg")
            throw new InvalidOperationException("step12b lost-ownership downgrade clobbered user copy");

        mem.SimulateUserCopy(CF_UNICODETEXT, EncodeUnicodeClipBytes("orig_before_dg_toctou"));
        if (!WriteClipTextCore(st, mem, "voice_dg_toctou", true, stopFn))
            throw new InvalidOperationException("step12c setup transient write failed");
        bool emptyOnLost2 = false;
        mem.OnOpen = () => { mem.SimulateUserCopy(CF_UNICODETEXT, EncodeUnicodeClipBytes("user_copy_during_open")); };
        mem.OnEmpty = () => { emptyOnLost2 = true; };
        if (WriteClipTextCore(st, mem, "must_not_clobber_2", false, stopFn, null, true, 0u, false, out dgIgnoredSeq, out dgReason))
            throw new InvalidOperationException("step12c post-open TOCTOU downgrade unexpectedly succeeded");
        mem.OnOpen = null;
        mem.OnEmpty = null;
        if (dgReason != "clipboard_changed" || emptyOnLost2 || st.RestorePending || st.SavedClip != null)
            throw new InvalidOperationException("step12c post-open TOCTOU downgrade state mismatch");
        if (DecodeUnicodeClipBytes(mem.Formats[CF_UNICODETEXT]) != "user_copy_during_open")
            throw new InvalidOperationException("step12c post-open TOCTOU downgrade clobbered user copy");

        // 11. Persistent SetFormatBytesWhenOpen failure after EmptyWhenOpen recovers prior saved snapshot in the same open lock
        mem.Formats.Clear();
        mem.Formats[mem.FormatPng] = png0;
        mem.Formats[CF_UNICODETEXT] = EncodeUnicodeClipBytes("orig_persist_set_fail");
        mem.OwnedBySelf = false;
        mem.Seq++;
        if (!WriteClipTextCore(st, mem, "voice_before_persist_set_fail", true, stopFn))
            throw new InvalidOperationException("step13 setup transient write failed");
        mem.FailNextSet = true;
        if (WriteClipTextCore(st, mem, "persist_fallback_set_fail", false, stopFn, null, true, 0u, false, out dgIgnoredSeq, out dgReason))
            throw new InvalidOperationException("step13 persistent set failure unexpectedly succeeded");
        if (dgReason != "clipboard_set_failed" || st.RestorePending || st.SavedClip != null)
            throw new InvalidOperationException("step13 persistent set failure state mismatch");
        if (!mem.Formats.ContainsKey(mem.FormatPng) || DecodeUnicodeClipBytes(mem.Formats[CF_UNICODETEXT]) != "orig_persist_set_fail" || !mem.Formats.ContainsKey(mem.FormatAviRestored))
            throw new InvalidOperationException("step13 persistent set failure did not recover prior snapshot in same lock");

        // 12. Transient EmptyWhenOpen failure must NOT stop active previous restore timer or discard pending restore
        mem.SimulateUserCopy(CF_UNICODETEXT, EncodeUnicodeClipBytes("orig_before_transient_empty_fail"));
        if (!WriteClipTextCore(st, mem, "voice_timer_alive", true, stopFn))
            throw new InvalidOperationException("step14 setup transient write failed");
        int stoppedBeforeTransientEmptyFail = stopped;
        mem.FailNextEmpty = true;
        if (WriteClipTextCore(st, mem, "voice_empty_fail_2", true, stopFn))
            throw new InvalidOperationException("step14 transient EmptyWhenOpen failure unexpectedly succeeded");
        if (stopped != stoppedBeforeTransientEmptyFail || !st.RestorePending || st.SavedClip == null || !IsCurrentTransientClipOwnedCore(st, mem))
            throw new InvalidOperationException("step14 transient EmptyWhenOpen failure stopped timer or corrupted pending state");
        FlushClipRestoreCore(st, mem, null, stopFn);
        if (st.RestorePending || DecodeUnicodeClipBytes(mem.Formats[CF_UNICODETEXT]) != "orig_before_transient_empty_fail")
            throw new InvalidOperationException("step14 original clipboard not restored after transient EmptyWhenOpen failure");

        // 13. v0.27.14 fallback_id receipt, concurrent overwrite rejection, double-hop plain-text restore rebinding (102->104->106),
        //     8-slot ConsumedFallbackIds ring (Ctrl+V(A) -> Ctrl+C(X) -> Ctrl+V(X)), clearAfterPasteIfFallbackId,
        //     and requireRestorableSnapshot guard.
        ClipGuardState fbSt = new ClipGuardState();
        MemClipStore fbMem = new MemClipStore();
        fbMem.Seq = 100u;
        uint fbSeqC = 0u; string fbReason = "";
        if (!WriteClipTextCore(fbSt, fbMem, "slot_c_text", false, stopFn, null, false, 0u, false, out fbSeqC, out fbReason) || fbSeqC == 0u || fbReason != "")
            throw new InvalidOperationException("step15a persistent fallback receipt failed");
        if (GetActiveFallbackIdCore(fbSt, fbMem) != fbSeqC || fbMem.Formats.ContainsKey(fbMem.FormatExcludeMonitor) || fbMem.Formats.ContainsKey(fbMem.FormatAviRestored))
            throw new InvalidOperationException("step15a fallback active id or plain-text check failed");

        // Concurrent external overwrite in micro-window during Close() must NOT mint a fallback_id receipt
        uint racedSeq = 0u;
        fbMem.OnClose = () => { fbMem.SimulateUserCopy(CF_UNICODETEXT, EncodeUnicodeClipBytes("ext_race_copy")); };
        bool racedOk = WriteClipTextCore(fbSt, fbMem, "raced_fallback", false, stopFn, null, false, 0u, false, out racedSeq, out fbReason);
        fbMem.OnClose = null;
        if (!racedOk || racedSeq != 0u || GetActiveFallbackIdCore(fbSt, fbMem) != 0u || DecodeUnicodeClipBytes(fbMem.Formats[CF_UNICODETEXT]) != "ext_race_copy")
            throw new InvalidOperationException("step15b concurrent overwrite minted stale fallback receipt");

        // Double-hop 1.2s plain-text restore rebinding: C written -> A borrows clipboard -> restore #1 -> B borrows clipboard -> restore #2
        if (!WriteClipTextCore(fbSt, fbMem, "slot_c_hop", false, stopFn, null, false, 0u, false, out fbSeqC, out fbReason) || fbSeqC == 0u)
            throw new InvalidOperationException("step15c setup C failed");
        uint hopIgnoredSeq;
        if (!WriteClipTextCore(fbSt, fbMem, "borrow_a_text", true, stopFn, null, false, 0u, true, out hopIgnoredSeq, out fbReason))
            throw new InvalidOperationException("step15c borrow A transient failed");
        FlushClipRestoreCore(fbSt, fbMem, null, stopFn);
        uint seqAfterHop1 = fbMem.SequenceNumber;
        if (DecodeUnicodeClipBytes(fbMem.Formats[CF_UNICODETEXT]) != "slot_c_hop" || fbMem.Formats.ContainsKey(fbMem.FormatAviRestored) || fbMem.Formats.ContainsKey(fbMem.FormatExcludeMonitor))
            throw new InvalidOperationException("step15c hop 1 restore must be clean plain text without hidden markers");
        if (GetActiveFallbackIdCore(fbSt, fbMem) != fbSeqC || fbSt.CurrentFallbackSeq != seqAfterHop1)
            throw new InvalidOperationException("step15c hop 1 failed to rebind logical fallback_id");
        if (!WriteClipTextCore(fbSt, fbMem, "borrow_b_text", true, stopFn, null, false, 0u, true, out hopIgnoredSeq, out fbReason))
            throw new InvalidOperationException("step15c borrow B transient failed");
        FlushClipRestoreCore(fbSt, fbMem, null, stopFn);
        uint seqAfterHop2 = fbMem.SequenceNumber;
        if (seqAfterHop2 == seqAfterHop1 || DecodeUnicodeClipBytes(fbMem.Formats[CF_UNICODETEXT]) != "slot_c_hop" || fbMem.Formats.ContainsKey(fbMem.FormatAviRestored) || fbMem.Formats.ContainsKey(fbMem.FormatExcludeMonitor))
            throw new InvalidOperationException("step15c hop 2 restore must remain clean plain text");
        if (GetActiveFallbackIdCore(fbSt, fbMem) != fbSeqC || fbSt.CurrentFallbackSeq != seqAfterHop2)
            throw new InvalidOperationException("step15c hop 2 failed to preserve logical fallback_id");

        // clearAfterPasteIfFallbackId rollback safety (M2):
        // (1) Failed transient write (SetFormatBytesWhenOpen fails) recovers original fallback text AND logical ID
        fbMem.FailNextSet = true;
        if (WriteClipTextCore(fbSt, fbMem, "slot_c_hop", true, stopFn, null, false, fbSeqC, true, out hopIgnoredSeq, out fbReason))
            throw new InvalidOperationException("step15d0 set failure unexpectedly succeeded");
        if (fbReason != "clipboard_set_failed" || DecodeUnicodeClipBytes(fbMem.Formats[CF_UNICODETEXT]) != "slot_c_hop" || GetActiveFallbackIdCore(fbSt, fbMem) != fbSeqC)
            throw new InvalidOperationException("step15d0 set failure lost original fallback text or logical id");

        // (2) Post-write abort before SendInput (focus drift / modifier / SendInput==0) flushes original fallback text AND logical ID
        if (!WriteClipTextCore(fbSt, fbMem, "slot_c_hop", true, stopFn, null, false, fbSeqC, true, out hopIgnoredSeq, out fbReason))
            throw new InvalidOperationException("step15d1 transient write failed");
        FlushClipRestoreCore(fbSt, fbMem, null, stopFn);
        if (DecodeUnicodeClipBytes(fbMem.Formats[CF_UNICODETEXT]) != "slot_c_hop" || GetActiveFallbackIdCore(fbSt, fbMem) != fbSeqC)
            throw new InvalidOperationException("step15d1 pre-injection flush wiped original fallback instead of restoring it");

        // (3) Post-SendInput success promotes matching fallback to ClearOnly -> clears clipboard on flush
        if (!WriteClipTextCore(fbSt, fbMem, "slot_c_hop", true, stopFn, null, false, fbSeqC, true, out hopIgnoredSeq, out fbReason))
            throw new InvalidOperationException("step15d2 clearAfterPasteIfFallbackId hit write failed");
        if (PromotePendingRestoreToClearOnlyCore(fbSt, fbSeqC + 999u))
            throw new InvalidOperationException("step15d2 mismatched id must not promote to ClearOnly");
        if (!PromotePendingRestoreToClearOnlyCore(fbSt, fbSeqC))
            throw new InvalidOperationException("step15d2 matching id failed to promote to ClearOnly");
        FlushClipRestoreCore(fbSt, fbMem, null, stopFn);
        if (fbMem.Formats.Count != 0 || GetActiveFallbackIdCore(fbSt, fbMem) != 0u)
            throw new InvalidOperationException("step15d2 promoted ClearOnly did not clear clipboard");

        fbMem.SimulateUserCopy(CF_UNICODETEXT, EncodeUnicodeClipBytes("user_x_protected"));
        if (!WriteClipTextCore(fbSt, fbMem, "auto_a_over_x", true, stopFn, null, false, fbSeqC, true, out hopIgnoredSeq, out fbReason))
            throw new InvalidOperationException("step15e clearAfterPasteIfFallbackId miss write failed");
        if (PromotePendingRestoreToClearOnlyCore(fbSt, fbSeqC))
            throw new InvalidOperationException("step15e non-fallback user clip must not promote to ClearOnly");
        FlushClipRestoreCore(fbSt, fbMem, null, stopFn);
        if (DecodeUnicodeClipBytes(fbMem.Formats[CF_UNICODETEXT]) != "user_x_protected")
            throw new InvalidOperationException("step15e clearAfterPasteIfFallbackId miss clobbered user X");

        // 8-slot ConsumedFallbackIds ring: Ctrl+V(A) -> Ctrl+C(X) -> Ctrl+V(X) records A and never pollutes ring with X
        uint fbSeqA = 0u;
        if (!WriteClipTextCore(fbSt, fbMem, "slot_a_manual", false, stopFn, null, false, 0u, false, out fbSeqA, out fbReason) || fbSeqA == 0u)
            throw new InvalidOperationException("step15f setup A failed");
        RecordPhysicalPasteShortcutCore(fbSt, fbMem);
        fbMem.SimulateUserCopy(CF_UNICODETEXT, EncodeUnicodeClipBytes("user_x_after_paste"));
        RecordPhysicalPasteShortcutCore(fbSt, fbMem);
        uint[] consumed = GetConsumedFallbackIdsSnapshotCore(fbSt);
        if (consumed.Length != 1 || consumed[0] != fbSeqA)
            throw new InvalidOperationException("step15f consumed ring mismatch after Ctrl+V(A)->Ctrl+C(X)->Ctrl+V(X)");
        // Fill 9 more distinct IDs to verify 8-slot FIFO wraparound
        for (uint k = 500u; k < 509u; k++) RecordConsumedFallbackIdCore(fbSt, k);
        uint[] wrapped = GetConsumedFallbackIdsSnapshotCore(fbSt);
        if (wrapped.Length != 8 || wrapped[0] != 501u || wrapped[7] != 508u)
            throw new InvalidOperationException("step15f 8-slot consumed ring wraparound mismatch");

        // requireRestorableSnapshot refuses overwrite on oversize/hung clipboard without touching EmptyWhenOpen
        fbMem.Formats.Clear();
        fbMem.Formats[fbMem.FormatPng] = png0;
        fbMem.OversizeFmt = (int)fbMem.FormatPng;
        fbMem.OwnedBySelf = false;
        fbMem.Seq++;
        bool touchedEmpty = false;
        fbMem.OnEmpty = () => { touchedEmpty = true; };
        bool reqRestOk = WriteClipTextCore(fbSt, fbMem, "must_not_overwrite_oversize", true, stopFn, null, false, 0u, true, out hopIgnoredSeq, out fbReason);
        fbMem.OnEmpty = null;
        fbMem.OversizeFmt = 0;
        if (reqRestOk || fbReason != "unrestorable_snapshot" || touchedEmpty || !fbMem.Formats.ContainsKey(fbMem.FormatPng))
            throw new InvalidOperationException("step15h requireRestorableSnapshot overwrote oversize clipboard");

        // requireRestorableSnapshot refuses overwrite on password-manager sensitive clipboard markers (M3) without touching EmptyWhenOpen,
        // while still allowing truly empty clipboard.
        foreach (uint pwFmt in new uint[] { fbMem.FormatViewerIgnore, fbMem.FormatViewerIgnoreSpaced, fbMem.FormatExcludeMonitor }) {
            fbMem.Formats.Clear();
            fbMem.Formats[CF_UNICODETEXT] = EncodeUnicodeClipBytes("p4ssw0rd_vault");
            fbMem.Formats[pwFmt] = DwordZeroBytes;
            fbMem.OwnedBySelf = false;
            fbMem.Seq++;
            bool pwTouchedEmpty = false;
            fbMem.OnEmpty = () => { pwTouchedEmpty = true; };
            bool pwOk = WriteClipTextCore(fbSt, fbMem, "deferred_must_not_clobber_pw", true, stopFn, null, false, 0u, true, out hopIgnoredSeq, out fbReason);
            fbMem.OnEmpty = null;
            if (pwOk || fbReason != "unrestorable_snapshot" || pwTouchedEmpty || DecodeUnicodeClipBytes(fbMem.Formats[CF_UNICODETEXT]) != "p4ssw0rd_vault" || !fbMem.Formats.ContainsKey(pwFmt))
                throw new InvalidOperationException("step15i requireRestorableSnapshot overwrote sensitive clipboard for fmt " + pwFmt);
        }
        fbMem.Formats.Clear();
        fbMem.OwnedBySelf = false;
        fbMem.Seq++;
        if (!WriteClipTextCore(fbSt, fbMem, "deferred_over_empty_ok", true, stopFn, null, false, 0u, true, out hopIgnoredSeq, out fbReason))
            throw new InvalidOperationException("step15j requireRestorableSnapshot rejected truly empty clipboard");
        FlushClipRestoreCore(fbSt, fbMem, null, stopFn);
        if (fbMem.Formats.Count != 0)
            throw new InvalidOperationException("step15j empty clipboard did not restore to empty");
    }

    private static bool OpenWin32ClipWithRetry(Win32ClipStore store) {
        for (int i = 0; i < 5; i++) {
            if (store.Open()) return true;
            Thread.Sleep(15);
        }
        return false;
    }

    public static void RunRealWin32ClipStoreSelfCheck() {
        Win32ClipStore store = _win32ClipStore;
        ClipGuardState st = new ClipGuardState();
        int armed = 0, stopped = 0;
        Action armFn = () => { armed++; };
        Action stopFn = () => { stopped++; };
        string runTag = "avi_sc_" + Guid.NewGuid().ToString("N");
        string baseText = "\u6D4B\u8BD5_" + runTag + "_base";
        string tempText = "\u8BED\u97F3\u4E34\u65F6_" + runTag + "_temp";
        byte[] basePng = new byte[] { 0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A, 0x00, 0x00, 0x00, 0x0D };
        uint pngFmt = store.FormatPng;
        if (pngFmt == 0u) throw new InvalidOperationException("win32 clip check: PNG format registration failed");
        bool wroteSelfCheck = false;
        uint lastOwnedSeq = 0u;
        byte[] baselinePng = null;
        try {
            if (!OpenWin32ClipWithRetry(store)) throw new InvalidOperationException("win32 clip check: initial OpenClipboard failed");
            try {
                if (!store.IsEmptyWhenOpen())
                    throw new InvalidOperationException("win32 clip check: refusing to run -RealClipboard on a non-empty clipboard");
                if (!store.EmptyWhenOpen()) throw new InvalidOperationException("win32 clip check: initial EmptyClipboard failed");
                wroteSelfCheck = true;
                if (!store.SetFormatBytesWhenOpen(CF_UNICODETEXT, EncodeUnicodeClipBytes(baseText)))
                    throw new InvalidOperationException("win32 clip check: SetClipboardData CF_UNICODETEXT failed");
                if (!store.SetFormatBytesWhenOpen(pngFmt, basePng))
                    throw new InvalidOperationException("win32 clip check: SetClipboardData PNG failed");
                if (store.ReadFormatBytesWhenOpen(pngFmt, 4096, out baselinePng) != ClipReadStatus.Ok || baselinePng == null || baselinePng.Length < basePng.Length)
                    throw new InvalidOperationException("win32 clip check: failed to read back baseline PNG snapshot");
                for (int i = 0; i < basePng.Length; i++) {
                    if (baselinePng[i] != basePng[i])
                        throw new InvalidOperationException("win32 clip check: baseline PNG prefix mismatch at " + i);
                }
            } finally {
                store.Close();
            }
            // Win32 CloseClipboard() bumps GetClipboardSequenceNumber() when committing writes;
            // sample lastOwnedSeq strictly after Close(), matching WriteClipTextCore.
            lastOwnedSeq = store.SequenceNumber;

            if (!WriteClipTextCore(st, store, tempText, true, stopFn))
                throw new InvalidOperationException("win32 clip check: transient WriteClipTextCore failed");
            lastOwnedSeq = store.SequenceNumber;
            if (!st.RestorePending || armed != 0 || !IsCurrentTransientClipOwnedCore(st, store))
                throw new InvalidOperationException("win32 clip check: transient write state mismatch before arm");
            ArmPendingClipRestoreCore(st, armFn);
            if (armed != 1)
                throw new InvalidOperationException("win32 clip check: explicit ArmPendingClipRestoreCore did not arm restore");

            if (!OpenWin32ClipWithRetry(store)) throw new InvalidOperationException("win32 clip check: OpenClipboard after transient write failed");
            try {
                byte[] curTxtRaw;
                if (store.ReadFormatBytesWhenOpen(CF_UNICODETEXT, 4096, out curTxtRaw) != ClipReadStatus.Ok)
                    throw new InvalidOperationException("win32 clip check: failed to read transient CF_UNICODETEXT");
                if (DecodeUnicodeClipBytes(curTxtRaw) != tempText)
                    throw new InvalidOperationException("win32 clip check: transient CF_UNICODETEXT mismatch");
                if (!store.HasFormatWhenOpen(store.FormatAviTransient) || !store.HasFormatWhenOpen(store.FormatExcludeMonitor) || !store.HasFormatWhenOpen(store.FormatCanHistory))
                    throw new InvalidOperationException("win32 clip check: transient exclusion markers missing");
            } finally {
                store.Close();
            }
            lastOwnedSeq = store.SequenceNumber;

            FlushClipRestoreCore(st, store, null, stopFn);
            lastOwnedSeq = store.SequenceNumber;
            if (st.RestorePending || st.SavedClip != null)
                throw new InvalidOperationException("win32 clip check: FlushClipRestoreCore did not clear pending state");

            if (!OpenWin32ClipWithRetry(store)) throw new InvalidOperationException("win32 clip check: OpenClipboard after restore failed");
            try {
                byte[] restTxtRaw;
                if (store.ReadFormatBytesWhenOpen(CF_UNICODETEXT, 4096, out restTxtRaw) != ClipReadStatus.Ok)
                    throw new InvalidOperationException("win32 clip check: failed to read restored CF_UNICODETEXT");
                if (DecodeUnicodeClipBytes(restTxtRaw) != baseText)
                    throw new InvalidOperationException("win32 clip check: restored CF_UNICODETEXT mismatch");
                byte[] restPng;
                if (store.ReadFormatBytesWhenOpen(pngFmt, 4096, out restPng) != ClipReadStatus.Ok || restPng == null || restPng.Length != baselinePng.Length)
                    throw new InvalidOperationException("win32 clip check: restored PNG missing or length mismatch vs baseline");
                for (int i = 0; i < baselinePng.Length; i++) {
                    if (restPng[i] != baselinePng[i])
                        throw new InvalidOperationException("win32 clip check: restored PNG byte mismatch at " + i);
                }
                for (int i = 0; i < basePng.Length; i++) {
                    if (restPng[i] != basePng[i])
                        throw new InvalidOperationException("win32 clip check: restored PNG prefix mismatch at " + i);
                }
                if (!store.HasFormatWhenOpen(store.FormatAviRestored))
                    throw new InvalidOperationException("win32 clip check: FormatAviRestored marker missing after restore");
            } finally {
                store.Close();
            }
            lastOwnedSeq = store.SequenceNumber;
        } finally {
            CancelClipRestoreCore(st, stopFn);
            if (wroteSelfCheck && OpenWin32ClipWithRetry(store)) {
                try {
                    if (store.SequenceNumber == lastOwnedSeq) {
                        byte[] curRaw;
                        if (store.ReadFormatBytesWhenOpen(CF_UNICODETEXT, 4096, out curRaw) == ClipReadStatus.Ok) {
                            string curTxt = DecodeUnicodeClipBytes(curRaw);
                            if (curTxt.IndexOf(runTag, StringComparison.Ordinal) >= 0 && (curTxt == baseText || curTxt == tempText)) {
                                store.EmptyWhenOpen();
                            }
                        }
                    }
                } finally {
                    store.Close();
                }
            }
            if (_clipHwnd != IntPtr.Zero) {
                try { DestroyWindow(_clipHwnd); } catch { }
                _clipHwnd = IntPtr.Zero;
            }
        }
    }

    private static bool RegionHasDistinctForeground(byte[] px, int stride, int bmpW, int bmpH, Rectangle rc, byte bgB, byte bgG, byte bgR) {
        int x0 = Math.Max(0, rc.Left);
        int x1 = Math.Min(bmpW, rc.Right);
        int y0 = Math.Max(2, rc.Top);
        int y1 = Math.Min(bmpH - 2, rc.Bottom);
        for (int y = y0; y < y1; y++) {
            int row = y * stride;
            for (int x = x0; x < x1; x++) {
                int idx = row + x * 4;
                byte a = px[idx + 3];
                if (a < 180) continue;
                int db = Math.Abs(px[idx] - bgB);
                int dg = Math.Abs(px[idx + 1] - bgG);
                int dr = Math.Abs(px[idx + 2] - bgR);
                if (db + dg + dr >= 36) return true;
            }
        }
        return false;
    }

    private static void VerifyHudLayoutCase(string label, string state, string customText, int dpi, int workW, int workH, bool zh, bool isToast, long elapsedSec, int maxDurSec, int warnRemSec, int bgCount, bool holdCancelPreview = false, string position = "bottom", int workX = 0, int workY = 0, bool expectTruncated = false) {
        float[] bars = new float[] { 0.15f, 0.35f, 0.65f, 0.90f, 1.00f, 0.85f, 0.60f, 0.30f, 0.12f };
        HudLayoutMetrics m;
        using (Bitmap bmp = RenderHudSnapshotWithMetrics(state, customText, dpi, workW, workH, bars, out m, elapsedSec, maxDurSec, warnRemSec, zh, isToast, bgCount, holdCancelPreview, position, workX, workY)) {
            if (bmp == null) throw new InvalidOperationException(label + ": null bitmap");
            if (bmp.Width != m.Width || bmp.Height != m.Height)
                throw new InvalidOperationException(label + ": bitmap size mismatch");
            if (m.Width <= 0 || m.Height <= 0 || m.Width > m.MaxWidth || m.Width < m.PadL + m.PadR)
                throw new InvalidOperationException(label + ": pill bounds invalid w=" + m.Width + " maxW=" + m.MaxWidth + " h=" + m.Height);
            if (expectTruncated) {
                if (!m.Truncated || m.Width != m.MaxWidth)
                    throw new InvalidOperationException(label + ": expected truncation at maxW=" + m.MaxWidth + " got w=" + m.Width);
            } else if (m.Truncated) {
                throw new InvalidOperationException(label + ": unexpected truncation w=" + m.Width + " maxW=" + m.MaxWidth);
            }
            if (isToast && string.Equals((position ?? "").Trim(), "center", StringComparison.OrdinalIgnoreCase)) {
                int minCenteredH = (int)Math.Round(52.0 * dpi / 96.0);
                if (!m.IsCentered || m.Height < minCenteredH)
                    throw new InvalidOperationException(label + ": centered toast height < " + minCenteredH + " got " + m.Height);
                int expectedCenterY = workY + (int)Math.Round(workH * 0.45);
                int actualCenterY = m.Y + (m.Height / 2);
                if (workH >= m.Height + 32 && Math.Abs(actualCenterY - expectedCenterY) > 1)
                    throw new InvalidOperationException(label + ": centered Y error > 1px (actual=" + actualCenterY + " expected=" + expectedCenterY + ")");
            }
            if (holdCancelPreview) {
                string expHold = FormatHoldCancelHint(zh);
                if (m.IsWaveRecording && m.HintText != expHold)
                    throw new InvalidOperationException(label + ": wave hold hint mismatch got=" + m.HintText);
                if (!m.IsWaveRecording && (m.HintText != ("(" + expHold + ")") || m.HintSegMeasuredW <= 0))
                    throw new InvalidOperationException(label + ": status hold hint mismatch got=" + m.HintText);
            }

            if (m.IsWaveRecording) {
                if (m.DurRect.Left < m.PadL)
                    throw new InvalidOperationException(label + ": DurRect violates left padding");
                if (m.DurRect.Width < m.DurMeasuredW || m.DurSlotW < m.DurMeasuredW)
                    throw new InvalidOperationException(label + ": DurRect overflows slot");
                if (m.DurRect.Right >= m.WaveRect.Left)
                    throw new InvalidOperationException(label + ": DurRect overlaps WaveRect (" + m.DurRect.Right + " >= " + m.WaveRect.Left + ")");
                if (m.WaveRect.Width <= 0)
                    throw new InvalidOperationException(label + ": WaveRect empty");
                if (!string.IsNullOrEmpty(m.HintText)) {
                    if (m.WaveRect.Right >= m.HintRect.Left)
                        throw new InvalidOperationException(label + ": WaveRect overlaps HintRect (" + m.WaveRect.Right + " >= " + m.HintRect.Left + ")");
                    if (m.HintRect.Width < m.HintMeasuredW || m.HintSlotW < m.HintMeasuredW)
                        throw new InvalidOperationException(label + ": HintRect overflows slot");
                }
                if (bgCount > 0) {
                    if (m.PadR >= m.PadL)
                        throw new InvalidOperationException(label + ": expected optical tighter PadR when badge present (padL=" + m.PadL + " padR=" + m.PadR + ")");
                    string expBadge = "+" + bgCount.ToString(CultureInfo.InvariantCulture);
                    if (m.BadgeText != expBadge)
                        throw new InvalidOperationException(label + ": BadgeText mismatch got=" + m.BadgeText);
                    if (m.BadgeRect.Width < m.BadgeMeasuredW || m.BadgeSlotW < m.BadgeMeasuredW)
                        throw new InvalidOperationException(label + ": BadgeRect overflows slot");
                    int prevRight = (!string.IsNullOrEmpty(m.HintText)) ? m.HintRect.Right : m.WaveRect.Right;
                    if (prevRight >= m.BadgeRect.Left)
                        throw new InvalidOperationException(label + ": BadgeRect overlaps previous segment (" + prevRight + " >= " + m.BadgeRect.Left + ")");
                    if (m.BadgeRect.Right > m.Width - m.PadR)
                        throw new InvalidOperationException(label + ": BadgeRect violates right padding (" + m.BadgeRect.Right + " > " + (m.Width - m.PadR) + ")");
                } else {
                    if (m.PadR != m.PadL)
                        throw new InvalidOperationException(label + ": expected symmetric PadR when no badge (padL=" + m.PadL + " padR=" + m.PadR + ")");
                    if (m.BadgeRect.Width != 0)
                        throw new InvalidOperationException(label + ": unexpected BadgeRect when bgCount=0");
                    int lastRight = (!string.IsNullOrEmpty(m.HintText)) ? m.HintRect.Right : m.WaveRect.Right;
                    if (lastRight > m.Width - m.PadR)
                        throw new InvalidOperationException(label + ": HintRect violates right padding");
                }
            } else {
                if (m.IconRect.Width > 0) {
                    if (m.IconRect.Left < m.PadL)
                        throw new InvalidOperationException(label + ": IconRect violates left padding");
                    if (m.MainTextRect.Width > 0 && m.IconRect.Right >= m.MainTextRect.Left)
                        throw new InvalidOperationException(label + ": IconRect overlaps MainTextRect");
                }
                if (!expectTruncated && m.MainTextRect.Width < m.MainMeasuredW + m.HintSegMeasuredW)
                    throw new InvalidOperationException(label + ": MainTextRect smaller than measured text");
                if (expectTruncated && m.MainTextRect.Width <= 0)
                    throw new InvalidOperationException(label + ": truncated MainTextRect empty");
                if (m.MainTextRect.Right > m.Width - m.PadR)
                    throw new InvalidOperationException(label + ": MainTextRect violates right padding");
            }

            Rectangle full = new Rectangle(0, 0, bmp.Width, bmp.Height);
            BitmapData bd = bmp.LockBits(full, ImageLockMode.ReadOnly, PixelFormat.Format32bppPArgb);
            try {
                int len = bd.Stride * bmp.Height;
                byte[] px = new byte[len];
                Marshal.Copy(bd.Scan0, px, 0, len);
                if (px[3] != 0)
                    throw new InvalidOperationException(label + ": top-left corner pixel not transparent (alpha=" + px[3] + ")");
                int midY = bmp.Height / 2;
                int bgSampleX = Math.Max(3, Math.Min(bmp.Width - 4, m.PadL / 2));
                int bgIdx = midY * bd.Stride + bgSampleX * 4;
                if (px[bgIdx + 3] < 180)
                    throw new InvalidOperationException(label + ": capsule interior unexpectedly transparent");
                byte bgB = px[bgIdx], bgG = px[bgIdx + 1], bgR = px[bgIdx + 2];

                if (m.IsWaveRecording) {
                    if (!RegionHasDistinctForeground(px, bd.Stride, bmp.Width, bmp.Height, m.DurRect, bgB, bgG, bgR))
                        throw new InvalidOperationException(label + ": DurRect has no rendered foreground pixels");
                    if (!RegionHasDistinctForeground(px, bd.Stride, bmp.Width, bmp.Height, m.WaveRect, bgB, bgG, bgR))
                        throw new InvalidOperationException(label + ": WaveRect has no rendered waveform pixels");
                    if (!string.IsNullOrEmpty(m.HintText) && !RegionHasDistinctForeground(px, bd.Stride, bmp.Width, bmp.Height, m.HintRect, bgB, bgG, bgR))
                        throw new InvalidOperationException(label + ": HintRect has no rendered hint pixels");
                    if (bgCount > 0 && !RegionHasDistinctForeground(px, bd.Stride, bmp.Width, bmp.Height, m.BadgeRect, bgB, bgG, bgR))
                        throw new InvalidOperationException(label + ": BadgeRect has no rendered badge pixels");
                } else {
                    if (m.IconRect.Width > 0 && !RegionHasDistinctForeground(px, bd.Stride, bmp.Width, bmp.Height, m.IconRect, bgB, bgG, bgR))
                        throw new InvalidOperationException(label + ": IconRect has no rendered icon pixels");
                    if (m.MainTextRect.Width > 0 && !RegionHasDistinctForeground(px, bd.Stride, bmp.Width, bmp.Height, m.MainTextRect, bgB, bgG, bgR))
                        throw new InvalidOperationException(label + ": MainTextRect has no rendered text pixels");
                }
            } finally {
                bmp.UnlockBits(bd);
            }
        }
    }

    public static int RunHudLayoutSelfCheck() {
        int cases = 0;
        int[][] dpiSpecs = new int[][] {
            new int[] { 96, 1920, 1080 },
            new int[] { 120, 1920, 1080 },
            new int[] { 144, 2560, 1440 },
            new int[] { 192, 3840, 2160 }
        };
        string[] enRecTexts = new string[] {
            "\u25CF Listening\u2026 (press Right Ctrl to end)",
            "\u25CF Listening\u2026 (release Right Ctrl to end)",
            "\u25CF Listening\u2026 (press Right Option to end)",
            "\u25CF Listening\u2026 (release ScrollLock to end)"
        };
        string[] zhRecTexts = new string[] {
            "\u25CF \u5F55\u97F3\u4E2D\u2026 (\u6309\u53F3 Ctrl \u7ED3\u675F)",
            "\u25CF \u5F55\u97F3\u4E2D\u2026 (\u677E\u5F00\u53F3 Ctrl \u7ED3\u675F)",
            "\u25CF \u5F55\u97F3\u4E2D\u2026 (\u6309\u53F3 Option \u7ED3\u675F)",
            "\u25CF \u5F55\u97F3\u4E2D\u2026 (\u677E\u5F00 ScrollLock \u7ED3\u675F)"
        };
        string[] mainStates = new string[] { "recognizing", "processing", "refining", "done", "copied" };
        string[] toastStates = new string[] {
            "cancelled", "empty", "no_mic", "mic_unavailable", "initial_silence", "mic_no_stream",
            "mic_permission", "mic_disconnected", "audio_recovered",
            "partial_asr", "partial_asr_unsaved", "partial_asr_copied", "partial_asr_copied_unsaved",
            "asr_empty_retry", "asr_empty", "paste_failed_retry", "paste_failed", "error"
        };

        foreach (int[] ds in dpiSpecs) {
            int dpi = ds[0], ww = ds[1], wh = ds[2];
            foreach (bool zh in new bool[] { false, true }) {
                string langTag = zh ? "zh" : "en";
                string[] recTexts = zh ? zhRecTexts : enRecTexts;
                for (int rIdx = 0; rIdx < recTexts.Length; rIdx++) {
                    long dur = (rIdx == 0) ? 0L : ((rIdx == 1) ? 59L : ((rIdx == 2) ? 65L : 605L));
                    foreach (int bg in new int[] { 0, 1, 2 }) {
                        VerifyHudLayoutCase("rec_" + langTag + "_dpi" + dpi + "_k" + rIdx + "_bg" + bg, "recording", recTexts[rIdx], dpi, ww, wh, zh, false, dur, 0, 0, bg);
                        cases++;
                    }
                }
                // Countdown warning (12s & 5s remaining, with and without bg_count badge)
                VerifyHudLayoutCase("rec_warn12_" + langTag + "_dpi" + dpi, "recording", recTexts[0], dpi, ww, wh, zh, false, 48L, 60, 15, 0);
                cases++;
                VerifyHudLayoutCase("rec_warn5_bg2_" + langTag + "_dpi" + dpi, "recording", recTexts[2], dpi, ww, wh, zh, false, 55L, 60, 15, 2);
                cases++;
                // Hold-to-cancel preview in recording (normal, bg_count=2, countdown) and cancellable main states
                VerifyHudLayoutCase("rec_hold_" + langTag + "_dpi" + dpi, "recording", recTexts[0], dpi, ww, wh, zh, false, 12L, 0, 0, 0, true);
                cases++;
                VerifyHudLayoutCase("rec_hold_bg2_" + langTag + "_dpi" + dpi, "recording", recTexts[2], dpi, ww, wh, zh, false, 65L, 600, 15, 2, true);
                cases++;
                VerifyHudLayoutCase("rec_hold_warn_" + langTag + "_dpi" + dpi, "recording", recTexts[0], dpi, ww, wh, zh, false, 55L, 60, 15, 1, true);
                cases++;
                VerifyHudLayoutCase("main_recognizing_hold_" + langTag + "_dpi" + dpi, "recognizing", "", dpi, ww, wh, zh, false, 0L, 0, 0, 0, true);
                cases++;
                VerifyHudLayoutCase("main_refining_hold_" + langTag + "_dpi" + dpi, "refining", "", dpi, ww, wh, zh, false, 0L, 0, 0, 0, true);
                cases++;

                // All non-wave main states + cancelling custom main copy
                foreach (string st in mainStates) {
                    VerifyHudLayoutCase("main_" + st + "_" + langTag + "_dpi" + dpi, st, "", dpi, ww, wh, zh, false, 0L, 0, 0, 0);
                    cases++;
                }
                string cancellingTxt = zh ? "\u25CB \u6B63\u5728\u53D6\u6D88\u2026" : "\u25CB Cancelling\u2026";
                VerifyHudLayoutCase("main_cancelling_" + langTag + "_dpi" + dpi, "processing", cancellingTxt, dpi, ww, wh, zh, false, 0L, 0, 0, 0);
                cases++;

                // All toast states + copied routed as toast
                foreach (string tst in toastStates) {
                    VerifyHudLayoutCase("toast_" + tst + "_" + langTag + "_dpi" + dpi, tst, "", dpi, ww, wh, zh, true, 0L, 0, 0, 0);
                    cases++;
                }
                VerifyHudLayoutCase("toast_copied_" + langTag + "_dpi" + dpi, "copied", "", dpi, ww, wh, zh, true, 0L, 0, 0, 0);
                cases++;

                // Centered alert capsules across all 4 DPI scales, negative-coordinate secondary screen, narrow workspace, and truncation
                string[] centerStates = new string[] {
                    "max_duration", "max_duration_warn", "initial_silence", "no_mic", "mic_permission", "queue_full",
                    "missing_asr_key", "config_drift", "capture_failed", "mic_disconnected",
                    "mic_unavailable", "mic_no_stream",
                    "error_retry", "error", "asr_empty_retry", "asr_empty", "paste_failed_retry", "paste_failed",
                    "partial_asr", "partial_asr_unsaved", "partial_asr_copied", "partial_asr_copied_unsaved"
                };
                foreach (string cst in centerStates) {
                    VerifyHudLayoutCase("center_" + cst + "_" + langTag + "_dpi" + dpi, cst, "", dpi, ww, wh, zh, true, 0L, 0, 0, 0, false, "center");
                    cases++;
                }
                VerifyHudLayoutCase("center_neg_screen_" + langTag + "_dpi" + dpi, "max_duration", "", dpi, ww, wh, zh, true, 0L, 0, 0, 0, false, "center", -ww, -200);
                cases++;
                int narrowW = (int)Math.Round(520.0 * dpi / 96.0);
                VerifyHudLayoutCase("center_narrow_" + langTag + "_dpi" + dpi, "no_mic", "", dpi, narrowW, wh, zh, true, 0L, 0, 0, 0, false, "center");
                cases++;
                string longCenterTxt = zh
                    ? "\u2715 Wayland \u5168\u5C40\u5FEB\u6377\u952E\u65E0\u6CD5\u6821\u9A8C\u5E94\u7528\u8303\u56F4\uFF0C\u8BF7\u8BBE scope=\"all\" \u6216\u7528 tmux \u5FEB\u6377\u952E\uFF08\u8D85\u957F\u6587\u6848\u622A\u65AD\u6821\u9A8C\u793A\u4F8B\u5185\u5BB9\u586B\u5145\uFF09"
                    : "\u2715 Wayland hotkey cannot check app scope; set scope=\"all\" or use tmux hotkey -- extra long suffix to verify single-line tail truncation at maxW=600px";
                VerifyHudLayoutCase("center_truncate_" + langTag + "_dpi" + dpi, "wayland_scope_unsupported", longCenterTxt, dpi, ww, wh, zh, true, 0L, 0, 0, 0, false, "center", 0, 0, true);
                cases++;
            }
        }
        return cases;
    }

    public static void RunToastSingleSlotSelfCheck() {
        Rectangle mon1 = new Rectangle(0, 0, 1920, 1080);
        Rectangle mon2 = new Rectangle(1920, 0, 2560, 1440);
        _headlessHudMode = true;
        _headlessDefaultWa = mon1;
        _headlessDefaultDpi = 96;
        try {
            // 1) Start recording on monitor 1 via production UpdateHud
            UpdateHud("recording", "", 0, "bottom", 60, 15, "", null, null, 2);
            if (_hud == null || !_hud.IsShown || !_hud.IsWaveRecording || _hud.CurrentBgCount != 2)
                throw new InvalidOperationException("single-slot check: UpdateHud recording bgCount=2 failed");
            if (_hud.AnchoredWorkArea != mon1 || _hud.AnchoredDpi != 96)
                throw new InvalidOperationException("single-slot check: initial monitor1 anchor mismatch");

            // 2) Simulate foreground moving to monitor 2 WITH NO active toast:
            //    in-place recording bg_count 2 -> 1 refresh MUST keep main pill anchored on monitor 1
            _headlessDefaultWa = mon2;
            _headlessDefaultDpi = 144;
            UpdateHud("recording", "", 0, "bottom", 60, 15, "", null, false, 1);
            if (!_hud.IsShown || !_hud.IsWaveRecording || _hud.CurrentBgCount != 1 || (_toastHud != null && _toastHud.IsShown))
                throw new InvalidOperationException("single-slot check: bgCount 2->1 refresh without toast failed");
            if (_hud.AnchoredWorkArea != mon1 || _hud.AnchoredDpi != 96)
                throw new InvalidOperationException("single-slot check: recording bgCount refresh jumped monitor without toast");

            // 3) Sequential toasts while foreground is on monitor 2 must reuse single _toastHud slot in-place and anchor to mon1
            string[] seqToasts = new string[] { "initial_silence", "mic_no_stream", "max_duration", "copied", "cancelled", "audio_recovered" };
            int[] expDurs = new int[] { 0, 4500, 5000, 5000, 1600, 2400 };
            HudPillForm firstToastRef = null;
            for (int i = 0; i < seqToasts.Length; i++) {
                UpdateHud(seqToasts[i], "", 0, "bottom", 0, 0, "toast", false, null, 0);
                if (_toastHud == null || !_toastHud.IsShown)
                    throw new InvalidOperationException("single-slot check: toast not shown at " + seqToasts[i]);
                if (firstToastRef == null) firstToastRef = _toastHud;
                if (!object.ReferenceEquals(_toastHud, firstToastRef))
                    throw new InvalidOperationException("single-slot check: toast slot instance changed");
                if (_toastHud.LastAutoHideMs != expDurs[i] || _toastHud.ShowUpdateCount != i + 1 || string.IsNullOrEmpty(_toastHud.CurrentText))
                    throw new InvalidOperationException("single-slot check: toast in-place replace mismatch at " + seqToasts[i]);
                if (_toastHud.AnchoredWorkArea != mon1 || _toastHud.AnchoredDpi != 96 || !_hud.IsShown)
                    throw new InvalidOperationException("single-slot check: toast anchor/main preservation failed at " + seqToasts[i]);
            }

            // 4) Refresh recording bg_count 1 -> 0 with clearToast=false while toast is active:
            //    must NOT jump to monitor 2 and must NOT clear active toast
            UpdateHud("recording", "", 0, "bottom", 60, 15, "", null, false, 0);
            if (!_hud.IsShown || !_hud.IsWaveRecording || _hud.CurrentBgCount != 0 || !_toastHud.IsShown)
                throw new InvalidOperationException("single-slot check: bgCount 1->0 clear failed");
            if (_hud.AnchoredWorkArea != mon1 || _hud.AnchoredDpi != 96)
                throw new InvalidOperationException("single-slot check: recording bgCount clear jumped monitor");

            // 5) clearMain=true hides main slot while non-failure toast keeps monitor 1 anchor in-place; hide_toast clears toast
            UpdateHud("cancelled", "", 0, "bottom", 0, 0, "toast", true, null, 0);
            if (_hud.IsShown || _hud.CurrentBgCount != 0 || !_toastHud.IsShown || !object.ReferenceEquals(_toastHud, firstToastRef))
                throw new InvalidOperationException("single-slot check: clearMain isolation failed");
            if (_toastHud.AnchoredWorkArea != mon1 || _toastHud.AnchoredDpi != 96)
                throw new InvalidOperationException("single-slot check: non-failure cancelled clearMain jumped monitor");
            UpdateHud("hide_toast", "", 0);
            if (_toastHud.IsShown)
                throw new InvalidOperationException("single-slot check: hide_toast failed");
            // 5b) Persistent initial_silence toast stays with LastAutoHideMs=0 and clears on hide_toast
            UpdateHud("initial_silence", "", 0, "bottom", 0, 0, "toast", false, null, 0);
            if (!_toastHud.IsShown || _toastHud.LastAutoHideMs != 0 || !object.ReferenceEquals(_toastHud, firstToastRef))
                throw new InvalidOperationException("single-slot check: persistent initial_silence toast failed");
            UpdateHud("hide_toast", "", 0);
            if (_toastHud.IsShown)
                throw new InvalidOperationException("single-slot check: hide_toast failed to clear initial_silence");
            // 5c) Dual-screen terminal failure re-anchor:
            //     - concurrent error_retry (clearMain=false) while main HUD is on mon1 MUST stay on mon1 (15000ms)
            //     - terminal error_retry / partial_asr_copied (clearMain=true) MUST bypass both main HUD and prior toast anchors -> mon2 (15000ms)
            //     - terminal failure with only prior toast visible on mon2 MUST bypass prior toast anchor -> mon1
            _headlessDefaultWa = mon1;
            _headlessDefaultDpi = 96;
            UpdateHud("recording", "", 0, "bottom", 60, 15, "", null, true, 1);
            if (!_hud.IsShown || _hud.AnchoredWorkArea != mon1 || _hud.AnchoredDpi != 96)
                throw new InvalidOperationException("single-slot check: reanchor setup recording on mon1 failed");
            _headlessDefaultWa = mon2;
            _headlessDefaultDpi = 144;
            UpdateHud("error_retry", "", 0, "bottom", 0, 0, "toast", false, null, 0);
            if (!_hud.IsShown || !_toastHud.IsShown || _toastHud.LastAutoHideMs != 15000 || _toastHud.AnchoredWorkArea != mon1 || _toastHud.AnchoredDpi != 96)
                throw new InvalidOperationException("single-slot check: concurrent error_retry (clearMain=false) jumped monitor");
            UpdateHud("error_retry", "", 0, "bottom", 0, 0, "toast", true, null, 0);
            if (_hud.IsShown || !_toastHud.IsShown || !object.ReferenceEquals(_toastHud, firstToastRef) || _toastHud.LastAutoHideMs != 15000 || _toastHud.AnchoredWorkArea != mon2 || _toastHud.AnchoredDpi != 144)
                throw new InvalidOperationException("single-slot check: terminal error_retry (clearMain=true) failed to re-anchor to mon2");
            _headlessDefaultWa = mon1;
            _headlessDefaultDpi = 96;
            UpdateHud("partial_asr_copied", "", 0, "bottom", 0, 0, "toast", true, null, 0);
            if (_hud.IsShown || !_toastHud.IsShown || !object.ReferenceEquals(_toastHud, firstToastRef) || _toastHud.LastAutoHideMs != 15000 || _toastHud.AnchoredWorkArea != mon1 || _toastHud.AnchoredDpi != 96)
                throw new InvalidOperationException("single-slot check: terminal partial_asr_copied (clearMain=true) failed to bypass prior toast anchor to mon1");
            foreach (string tfSt in new string[] { "error_retry", "error", "asr_empty_retry", "asr_empty", "paste_failed_retry", "paste_failed", "partial_asr", "partial_asr_unsaved", "partial_asr_copied", "partial_asr_copied_unsaved" }) {
                if (!IsTerminalFailureToastState(tfSt))
                    throw new InvalidOperationException("single-slot check: missing terminal failure state " + tfSt);
                UpdateHud(tfSt, "", 0, "center", 0, 0, "toast", true, null, 0);
                if (_toastHud.LastAutoHideMs != 15000 || !_toastHud.IsCenteredToast)
                    throw new InvalidOperationException("single-slot check: terminal failure centered/15000ms mismatch for " + tfSt);
            }
            if (IsTerminalFailureToastState("cancelled") || IsTerminalFailureToastState("copied") || IsTerminalFailureToastState("refiner_fallback") || IsTerminalFailureToastState("initial_silence"))
                throw new InvalidOperationException("single-slot check: non-failure state marked terminal failure");
            UpdateHud("hide_all", "", 0);
            _headlessDefaultWa = mon2;
            _headlessDefaultDpi = 144;

            // 5) Fresh recording start (not already recording) DOES re-anchor to monitor 2
            UpdateHud("recording", "", 0, "bottom", 60, 15, "", null, true, 0);
            if (!_hud.IsShown || _hud.AnchoredWorkArea != mon2 || _hud.AnchoredDpi != 144)
                throw new InvalidOperationException("single-slot check: fresh recording failed to re-anchor to monitor2");

            // 6) Hold-cancel preview works ONLY on cancellable main states, preserves anchor/toast/bgCount,
            //    survives single-pass bg_count refresh without flashing, and restores cleanly
            UpdateHud("recording", "\u25CF \u5F55\u97F3\u4E2D\u2026 (\u6309\u53F3 Ctrl \u7ED3\u675F)", 0, "bottom", 60, 15, "", null, false, 2);
            UpdateHud("audio_recovered", "", 0, "bottom", 0, 0, "toast", false, null, 0);
            _hud.SetHoldCancelPreview(true, true);
            if (!_hud.HoldCancelPreviewActive || _hud.LastRenderedHint != FormatHoldCancelHint(true) || _hud.CurrentBgCount != 2 || _hud.AnchoredWorkArea != mon2 || !_toastHud.IsShown)
                throw new InvalidOperationException("single-slot check: recording hold preview failed");
            WinHotkeyEngine prevEng = _hotkeyEngine;
            try {
                WinHotkeyEngine simEng = new WinHotkeyEngine(0xA3u, false, 500, 800, 250, 180, false);
                HotkeyStepResult simD = simEng.ProcessKeyEvent(0xA3u, 0x1D, true, true, false, 1000UL, vk => vk == 0xA3u);
                simEng.OnHoldHintTimeout(simD.TimerGen, 1250UL, vk => vk == 0xA3u);
                _hotkeyEngine = simEng;
                int beforeUpd = _hud.ShowUpdateCount;
                UpdateHud("recording", "\u25CF \u5F55\u97F3\u4E2D\u2026 (\u6309\u53F3 Ctrl \u7ED3\u675F)", 0, "bottom", 60, 15, "", null, false, 1);
                if (_hud.ShowUpdateCount != beforeUpd + 1 || !_hud.HoldCancelPreviewActive || _hud.LastRenderedHint != FormatHoldCancelHint(true) || _hud.CurrentBgCount != 1 || _hud.AnchoredWorkArea != mon2 || !_toastHud.IsShown)
                    throw new InvalidOperationException("single-slot check: single-pass bgCount refresh during hold preview failed");
            } finally {
                _hotkeyEngine = prevEng;
            }
            _hud.SetHoldCancelPreview(false, true);
            if (_hud.HoldCancelPreviewActive || _hud.LastRenderedHint == FormatHoldCancelHint(true) || _hud.CurrentBgCount != 1 || !_toastHud.IsShown)
                throw new InvalidOperationException("single-slot check: recording hold preview restore failed");

            UpdateHud("refining", "\u25C8 Refining\u2026", 0, "bottom", 0, 0, "main", null, false, 0);
            _hud.SetHoldCancelPreview(true, true);
            if (!_hud.HoldCancelPreviewActive || _hud.LastRenderedHint != ("(" + FormatHoldCancelHint(false) + ")"))
                throw new InvalidOperationException("single-slot check: refining hold preview en failed");
            _hud.SetHoldCancelPreview(false, true);
            if (_hud.HoldCancelPreviewActive || _hud.LastRenderedHint != "")
                throw new InvalidOperationException("single-slot check: refining hold preview restore failed");

            // Non-cancellable main states (done / copied / hidden) MUST ignore hold preview
            UpdateHud("done", "", 900, "bottom", 0, 0, "main", null, false, 0);
            _hud.SetHoldCancelPreview(true, true);
            if (_hud.HoldCancelPreviewActive)
                throw new InvalidOperationException("single-slot check: done must ignore hold preview");
            UpdateHud("copied", "", 5000, "bottom", 0, 0, "main", null, false, 0);
            _hud.SetHoldCancelPreview(true, true);
            if (_hud.HoldCancelPreviewActive)
                throw new InvalidOperationException("single-slot check: copied must ignore hold preview");

            UpdateHud("hide_all", "", 0);
            _hud.SetHoldCancelPreview(true, true);
            if (_hud.IsShown || _toastHud.IsShown || _hud.HoldCancelPreviewActive)
                throw new InvalidOperationException("single-slot check: hide_all failed");

            // 7) Centered toast multi-screen isolation + SyncAnchor no-op + same-DPI font rebuild
            _headlessDefaultWa = mon1;
            _headlessDefaultDpi = 96;
            UpdateHud("recording", "", 0, "bottom", 60, 15, "", null, true, 2);
            if (!_hud.IsShown || _hud.AnchoredWorkArea != mon1 || _hud.AnchoredDpi != 96)
                throw new InvalidOperationException("single-slot check: center-iso init main on mon1 failed");

            _headlessDefaultWa = mon2;
            _headlessDefaultDpi = 144;
            UpdateHud("initial_silence", "", 0, "center", 0, 0, "toast", false, null, 0);
            if (!_toastHud.IsShown || !_toastHud.IsCenteredToast || _toastHud.AnchoredWorkArea != mon2 || _toastHud.AnchoredDpi != 144 || _hud.AnchoredWorkArea != mon1 || _hud.AnchoredDpi != 96)
                throw new InvalidOperationException("single-slot check: center-iso centered toast did not isolate mon2 anchor from mon1 main");
            int centerSavedX = _toastHud.LastX;
            int centerSavedY = _toastHud.LastY;
            // Main pill updates (bgCount, hold preview, recognizing/refining) MUST NOT move centered toast
            UpdateHud("recording", "", 0, "bottom", 60, 15, "", null, false, 1);
            _hud.SetHoldCancelPreview(true, true);
            _hud.SetHoldCancelPreview(false, true);
            UpdateHud("recognizing", "", 0, "bottom", 0, 0, "main", null, false, 0);
            UpdateHud("refining", "", 0, "bottom", 0, 0, "main", null, false, 0);
            _toastHud.SyncAnchor(mon1, 96, "bottom", true);
            if (!_toastHud.IsCenteredToast || _toastHud.AnchoredWorkArea != mon2 || _toastHud.AnchoredDpi != 144 || _toastHud.LastX != centerSavedX || _toastHud.LastY != centerSavedY)
                throw new InvalidOperationException("single-slot check: center-iso main updates or SyncAnchor moved centered toast");

            // Same-DPI centered <-> normal toast transition MUST rebuild font size (16px -> ~12px at 96 DPI)
            _headlessDefaultWa = mon1;
            _headlessDefaultDpi = 96;
            UpdateHud("max_duration", "", 0, "center", 0, 0, "toast", false, null, 0);
            float centeredFontPx = _toastHud.CurrentFontSizePx;
            if (!_toastHud.IsCenteredToast || centeredFontPx < 15.0f)
                throw new InvalidOperationException("single-slot check: center-iso centered font expected >=15px at 96 DPI, got " + centeredFontPx);
            UpdateHud("audio_recovered", "", 0, "bottom", 0, 0, "toast", false, null, 0);
            float normalFontPx = _toastHud.CurrentFontSizePx;
            if (_toastHud.IsCenteredToast || normalFontPx >= 14.0f || normalFontPx <= 0f)
                throw new InvalidOperationException("single-slot check: center-iso same-DPI switch back to normal toast did not rebuild font (got " + normalFontPx + ")");

            // Solo centered toast on mon2 MUST NOT trap a fresh recording on mon1
            UpdateHud("hide_all", "", 0);
            _headlessDefaultWa = mon2;
            _headlessDefaultDpi = 144;
            UpdateHud("max_duration", "", 0, "center", 0, 0, "toast", false, null, 0);
            if (_hud.IsShown || !_toastHud.IsShown || !_toastHud.IsCenteredToast || _toastHud.AnchoredWorkArea != mon2)
                throw new InvalidOperationException("single-slot check: center-iso solo centered toast on mon2 failed");
            _headlessDefaultWa = mon1;
            _headlessDefaultDpi = 96;
            UpdateHud("recording", "", 0, "bottom", 60, 15, "", null, false, 0);
            if (!_hud.IsShown || _hud.AnchoredWorkArea != mon1 || _hud.AnchoredDpi != 96 || !_toastHud.IsShown || _toastHud.AnchoredWorkArea != mon2)
                throw new InvalidOperationException("single-slot check: center-iso fresh recording trapped by solo centered toast on mon2");
            UpdateHud("hide_all", "", 0);

            // 8) Native last-15s centered countdown toast lifecycle (host clock, zero IPC storm)
            if (FormatMaxDurationWarnText(15, true) != "! \u5373\u5C06\u8FBE\u6700\u957F\u65F6\u957F\uFF0C15s \u540E\u81EA\u52A8\u505C\u6B62")
                throw new InvalidOperationException("countdown check: zh 15s copy mismatch");
            if (FormatMaxDurationWarnText(1, false) != "! Max duration soon \u2014 stopping in 1s")
                throw new InvalidOperationException("countdown check: en 1s copy mismatch");
            if (FormatMaxDurationWarnText(0, true) != "! \u5373\u5C06\u8FBE\u6700\u957F\u65F6\u957F\uFF0C1s \u540E\u81EA\u52A8\u505C\u6B62")
                throw new InvalidOperationException("countdown check: clamp 0->1 mismatch");

            UpdateHud("recording", "\u25CF \u5F55\u97F3\u4E2D\u2026 (\u6309\u53F3 Ctrl \u7ED3\u675F)", 0, "bottom", 60, 15, "", null, true, 0);
            _hud.StepTestRecordingFrame(0.3f, 44L, true);
            if (_toastHud != null && _toastHud.IsShown)
                throw new InvalidOperationException("countdown check: fired before warn window");

            _hud.StepTestRecordingFrame(0.3f, 45L, true);
            if (_toastHud == null || !_toastHud.IsShown || !_toastHud.IsCenteredToast || _toastHud.CurrentStateName != "max_duration_warn" || _toastHud.LastAutoHideMs != 15000 || _toastHud.CurrentText != FormatMaxDurationWarnText(15, true))
                throw new InvalidOperationException("countdown check: failed to enter 15s centered countdown");
            int warnUpd15 = _toastHud.ShowUpdateCount;
            _hud.StepTestRecordingFrame(0.3f, 45L, true);
            if (_toastHud.ShowUpdateCount != warnUpd15)
                throw new InvalidOperationException("countdown check: redundant redraw within same integer second");

            // Non-center toast (clearMain=false) is suppressed during active countdown
            UpdateHud("copied", "", 0, "bottom", 0, 0, "toast", false, null, 0);
            if (!_toastHud.IsShown || _toastHud.CurrentStateName != "max_duration_warn")
                throw new InvalidOperationException("countdown check: non-center toast clobbered countdown");

            // Descending to 1s and clamping >=1s at elapsed >= maxDuration
            _hud.StepTestRecordingFrame(0.3f, 59L, true);
            int warnUpd1 = _toastHud.ShowUpdateCount;
            if (_toastHud.CurrentText != FormatMaxDurationWarnText(1, true))
                throw new InvalidOperationException("countdown check: 1s text mismatch");
            _hud.StepTestRecordingFrame(0.3f, 60L, true);
            if (_toastHud.ShowUpdateCount != warnUpd1 || _toastHud.CurrentText != FormatMaxDurationWarnText(1, true))
                throw new InvalidOperationException("countdown check: failed to clamp >=1s without extra redraw");

            // initial_silence preempts countdown and is never clobbered; hide_toast restores countdown
            UpdateHud("initial_silence", "", 0, "center", 0, 0, "toast", false, null, 0);
            if (!_toastHud.IsShown || _toastHud.CurrentStateName != "initial_silence")
                throw new InvalidOperationException("countdown check: initial_silence failed to preempt countdown");
            _hud.StepTestRecordingFrame(0.3f, 59L, true);
            if (!_toastHud.IsShown || _toastHud.CurrentStateName != "initial_silence")
                throw new InvalidOperationException("countdown check: countdown tick clobbered initial_silence");
            UpdateHud("hide_toast", "", 0);
            if (_toastHud.IsShown)
                throw new InvalidOperationException("countdown check: hide_toast failed to clear initial_silence");
            _hud.StepTestRecordingFrame(0.3f, 59L, true);
            if (!_toastHud.IsShown || _toastHud.CurrentStateName != "max_duration_warn" || _toastHud.CurrentText != FormatMaxDurationWarnText(1, true))
                throw new InvalidOperationException("countdown check: countdown failed to restore after hide_toast");

            // Seamless transition to 5000ms centered max_duration followed by recognizing (clearToast=false)
            UpdateHud("max_duration", "", 0, "center", 0, 0, "toast", false, null, 0);
            if (!_toastHud.IsShown || _toastHud.CurrentStateName != "max_duration" || _toastHud.LastAutoHideMs != 5000)
                throw new InvalidOperationException("countdown check: max_duration failed to replace countdown");
            UpdateHud("recognizing", "", 0, "bottom", 0, 0, "main", null, false, 0);
            if (!_hud.IsShown || !_toastHud.IsShown || _toastHud.CurrentStateName != "max_duration")
                throw new InvalidOperationException("countdown check: recognizing failed to preserve max_duration");

            // Early manual stop immediately dismisses active countdown
            UpdateHud("hide_all", "", 0);
            UpdateHud("recording", "\u25CF Listening\u2026 (press Right Ctrl to end)", 0, "bottom", 60, 15, "", null, true, 0);
            _hud.StepTestRecordingFrame(0.3f, 50L, true);
            if (!_toastHud.IsShown || _toastHud.CurrentStateName != "max_duration_warn" || _toastHud.CurrentText != FormatMaxDurationWarnText(10, false))
                throw new InvalidOperationException("countdown check: en 10s countdown failed");
            UpdateHud("recognizing", "", 0, "bottom", 0, 0, "main", null, false, 0);
            if (!_hud.IsShown || _toastHud.IsShown)
                throw new InvalidOperationException("countdown check: early stop failed to dismiss countdown");

            // Cancel (clearMain=true) replaces active countdown cleanly
            UpdateHud("hide_all", "", 0);
            UpdateHud("recording", "\u25CF \u5F55\u97F3\u4E2D\u2026 (\u6309\u53F3 Ctrl \u7ED3\u675F)", 0, "bottom", 60, 15, "", null, true, 0);
            _hud.StepTestRecordingFrame(0.3f, 50L, true);
            UpdateHud("cancelled", "", 0, "bottom", 0, 0, "toast", true, null, 0);
            if (_hud.IsShown || !_toastHud.IsShown || _toastHud.CurrentStateName != "cancelled")
                throw new InvalidOperationException("countdown check: cancel failed to replace countdown");

            // Short caps (maxDuration <= 15) never show centered countdown even with production bottom-pill warnRemainSec
            UpdateHud("hide_all", "", 0);
            UpdateHud("recording", "\u25CF \u5F55\u97F3\u4E2D\u2026 (\u6309\u53F3 Ctrl \u7ED3\u675F)", 0, "bottom", 10, 3, "", null, true, 0);
            _hud.StepTestRecordingFrame(0.3f, 5L, true);
            _hud.StepTestRecordingFrame(0.3f, 8L, true);
            if (_toastHud.IsShown)
                throw new InvalidOperationException("countdown check: short cap 10s (warnRemain=3) showed countdown");

            UpdateHud("hide_all", "", 0);
            UpdateHud("recording", "\u25CF \u5F55\u97F3\u4E2D\u2026 (\u6309\u53F3 Ctrl \u7ED3\u675F)", 0, "bottom", 15, 5, "", null, true, 0);
            _hud.StepTestRecordingFrame(0.3f, 10L, true);
            _hud.StepTestRecordingFrame(0.3f, 12L, true);
            if (_toastHud.IsShown)
                throw new InvalidOperationException("countdown check: boundary cap 15s (warnRemain=5) showed countdown");

            // Medium cap (20s, production bottom-pill warnRemain=6) uses fixed 15s centered threshold
            UpdateHud("hide_all", "", 0);
            UpdateHud("recording", "\u25CF \u5F55\u97F3\u4E2D\u2026 (\u6309\u53F3 Ctrl \u7ED3\u675F)", 0, "bottom", 20, 6, "", null, true, 0);
            _hud.StepTestRecordingFrame(0.3f, 4L, true);
            if (_toastHud.IsShown)
                throw new InvalidOperationException("countdown check: medium cap 20s fired at remain=16s");
            _hud.StepTestRecordingFrame(0.3f, 5L, true);
            if (!_toastHud.IsShown || _toastHud.CurrentStateName != "max_duration_warn" || _toastHud.CurrentText != FormatMaxDurationWarnText(15, true))
                throw new InvalidOperationException("countdown check: medium cap 20s failed to enter fixed 15s centered countdown");

            // Medium cap (44.9s -> ceil 45s, production bottom-pill warnRemain=10) uses fixed 15s centered threshold
            UpdateHud("hide_all", "", 0);
            UpdateHud("recording", "\u25CF \u5F55\u97F3\u4E2D\u2026 (\u6309\u53F3 Ctrl \u7ED3\u675F)", 0, "bottom", 45, 10, "", null, true, 0);
            _hud.StepTestRecordingFrame(0.3f, 29L, true);
            if (_toastHud.IsShown)
                throw new InvalidOperationException("countdown check: medium cap 45s fired at remain=16s");
            _hud.StepTestRecordingFrame(0.3f, 30L, true);
            if (!_toastHud.IsShown || _toastHud.CurrentStateName != "max_duration_warn" || _toastHud.CurrentText != FormatMaxDurationWarnText(15, true))
                throw new InvalidOperationException("countdown check: medium cap 45s failed to enter fixed 15s centered countdown");
            UpdateHud("hide_all", "", 0);
        } finally {
            _headlessHudMode = false;
            _headlessDefaultWa = Rectangle.Empty;
            _headlessDefaultDpi = 96;
            if (_hud != null) { try { _hud.Dispose(); } catch { } _hud = null; }
            if (_toastHud != null) { try { _toastHud.Dispose(); } catch { } _toastHud = null; }
        }
    }

    public static int RunHotkeyFsmSelfCheck() {
        int checks = 0;
        const uint VK_RCTRL = 0xA3u;
        const uint VK_CTRL = 0x11u;
        const uint VK_C = 0x43u;
        const uint VK_A = 0x41u;
        Func<uint, bool> noneDown = vk => false;
        Func<uint, bool> onlyTargetDown = vk => vk == VK_RCTRL;

        // 1) Short tap (<=500ms) -> toggle, boundary 500ms -> toggle, companion VK_CONTROL ignored
        WinHotkeyEngine eng = new WinHotkeyEngine(VK_RCTRL, false, 500, 800, 250, 180, false);
        HotkeyStepResult s1d = eng.ProcessKeyEvent(VK_RCTRL, 0x1D, true, true, false, 1000UL, onlyTargetDown);
        if (!s1d.ArmTimers || s1d.HintDelayMs != 250 || s1d.CancelDelayMs != 800 || (s1d.Events != null && s1d.Events.Count > 0))
            throw new InvalidOperationException("fsm check 1a: tap down arm mismatch");
        HotkeyStepResult s1c = eng.ProcessKeyEvent(VK_CTRL, 0x1D, false, true, false, 1010UL, onlyTargetDown);
        if (eng.ChordTainted || s1c.CancelTimers)
            throw new InvalidOperationException("fsm check 1b: companion VK_CONTROL must not taint");
        HotkeyStepResult s1u = eng.ProcessKeyEvent(VK_RCTRL, 0x1D, true, false, true, 1120UL, noneDown);
        if (!s1u.CancelTimers || s1u.ClearHoldPreview || s1u.Events == null || s1u.Events.Count != 1 || s1u.Events[0].Kind != "toggle")
            throw new InvalidOperationException("fsm check 1c: short tap 120ms toggle mismatch");
        checks++;

        // Boundary 500ms exact -> toggle
        eng.ProcessKeyEvent(VK_RCTRL, 0x1D, true, true, false, 2000UL, onlyTargetDown);
        HotkeyStepResult s1b = eng.ProcessKeyEvent(VK_RCTRL, 0x1D, true, false, true, 2500UL, noneDown);
        if (s1b.Events == null || s1b.Events.Count != 1 || s1b.Events[0].Kind != "toggle")
            throw new InvalidOperationException("fsm check 1d: boundary 500ms toggle mismatch");
        checks++;

        // 2) Hesitation deadzone (501ms..799ms): 250ms preview activates, release clears preview and emits ZERO events
        HotkeyStepResult s2d = eng.ProcessKeyEvent(VK_RCTRL, 0x1D, true, true, false, 3000UL, onlyTargetDown);
        HotkeyStepResult s2h = eng.OnHoldHintTimeout(s2d.TimerGen, 3250UL, onlyTargetDown);
        if (!s2h.ShowHoldPreview || !eng.HoldHintShown)
            throw new InvalidOperationException("fsm check 2a: 250ms hold preview failed");
        HotkeyStepResult s2u = eng.ProcessKeyEvent(VK_RCTRL, 0x1D, true, false, true, 3600UL, noneDown);
        if (!s2u.CancelTimers || !s2u.ClearHoldPreview || (s2u.Events != null && s2u.Events.Count > 0))
            throw new InvalidOperationException("fsm check 2b: 600ms deadzone must be silent and clear preview");
        // Boundaries 501ms and 799ms
        eng.ProcessKeyEvent(VK_RCTRL, 0x1D, true, true, false, 4000UL, onlyTargetDown);
        HotkeyStepResult s2b1 = eng.ProcessKeyEvent(VK_RCTRL, 0x1D, true, false, true, 4501UL, noneDown);
        if (s2b1.Events != null && s2b1.Events.Count > 0)
            throw new InvalidOperationException("fsm check 2c: 501ms deadzone must be silent");
        eng.ProcessKeyEvent(VK_RCTRL, 0x1D, true, true, false, 5000UL, onlyTargetDown);
        HotkeyStepResult s2b2 = eng.ProcessKeyEvent(VK_RCTRL, 0x1D, true, false, true, 5799UL, noneDown);
        if (s2b2.Events != null && s2b2.Events.Count > 0)
            throw new InvalidOperationException("fsm check 2d: 799ms deadzone must be silent");
        checks++;

        // 3) Real-time 800ms hold_cancel BEFORE keyup + keyup swallowed even after >8000ms + stale gen ignored
        HotkeyStepResult s3d = eng.ProcessKeyEvent(VK_RCTRL, 0x1D, true, true, false, 6000UL, onlyTargetDown);
        ulong g3 = s3d.TimerGen;
        HotkeyStepResult s3h = eng.OnHoldHintTimeout(g3, 6250UL, onlyTargetDown);
        if (!s3h.ShowHoldPreview) throw new InvalidOperationException("fsm check 3a: hint at 250ms");
        HotkeyStepResult s3c = eng.OnHoldCancelTimeout(g3, 6800UL, onlyTargetDown);
        if (!eng.HoldFired || !s3c.ArmPreviewSafetyClear || s3c.Events == null || s3c.Events.Count != 1 || s3c.Events[0].Kind != "hold_cancel" || s3c.Events[0].HoldMs != 800)
            throw new InvalidOperationException("fsm check 3b: real-time 800ms hold_cancel mismatch");
        // Stale timer callback must be ignored
        HotkeyStepResult s3stale = eng.OnHoldCancelTimeout(g3, 6900UL, onlyTargetDown);
        if (s3stale.Events != null && s3stale.Events.Count > 0)
            throw new InvalidOperationException("fsm check 3c: stale timer fired");
        // Keyup after 12000ms (>8000ms old cap) MUST be swallowed cleanly
        HotkeyStepResult s3u = eng.ProcessKeyEvent(VK_RCTRL, 0x1D, true, false, true, 18000UL, noneDown);
        if ((s3u.Events != null && s3u.Events.Count > 0) || eng.TargetDown || eng.HoldFired)
            throw new InvalidOperationException("fsm check 3d: post-hold_cancel keyup after 12s not swallowed");
        checks++;

        // 4) Timer jitter fallback: keyup at 805ms before timer fires still emits hold_cancel once
        HotkeyStepResult s4d = eng.ProcessKeyEvent(VK_RCTRL, 0x1D, true, true, false, 20000UL, onlyTargetDown);
        eng.OnHoldHintTimeout(s4d.TimerGen, 20250UL, onlyTargetDown);
        HotkeyStepResult s4u = eng.ProcessKeyEvent(VK_RCTRL, 0x1D, true, false, true, 20805UL, noneDown);
        if (s4u.Events == null || s4u.Events.Count != 1 || s4u.Events[0].Kind != "hold_cancel" || s4u.Events[0].HoldMs != 805 || !s4u.ArmPreviewSafetyClear)
            throw new InvalidOperationException("fsm check 4: jitter fallback hold_cancel mismatch");
        checks++;

        // 5) Chord taint (RControl+C) before 250ms AND during 250-800ms preview restores preview immediately
        HotkeyStepResult s5d = eng.ProcessKeyEvent(VK_RCTRL, 0x1D, true, true, false, 22000UL, onlyTargetDown);
        HotkeyStepResult s5c = eng.ProcessKeyEvent(VK_C, 0x2E, false, true, false, 22100UL, vk => vk == VK_RCTRL || vk == VK_C);
        if (!eng.ChordTainted || !s5c.CancelTimers)
            throw new InvalidOperationException("fsm check 5a: early chord taint failed");
        if (eng.OnHoldHintTimeout(s5d.TimerGen, 22250UL, vk => vk == VK_RCTRL || vk == VK_C).ShowHoldPreview)
            throw new InvalidOperationException("fsm check 5b: tainted hint must not show");
        eng.ProcessKeyEvent(VK_C, 0x2E, false, false, true, 22150UL, onlyTargetDown);
        HotkeyStepResult s5u = eng.ProcessKeyEvent(VK_RCTRL, 0x1D, true, false, true, 22900UL, noneDown);
        if (s5u.Events != null && s5u.Events.Count > 0)
            throw new InvalidOperationException("fsm check 5c: tainted release must be silent");

        HotkeyStepResult s5d2 = eng.ProcessKeyEvent(VK_RCTRL, 0x1D, true, true, false, 24000UL, onlyTargetDown);
        HotkeyStepResult s5h2 = eng.OnHoldHintTimeout(s5d2.TimerGen, 24250UL, onlyTargetDown);
        if (!s5h2.ShowHoldPreview) throw new InvalidOperationException("fsm check 5d: preview did not activate");
        HotkeyStepResult s5c2 = eng.ProcessKeyEvent(VK_C, 0x2E, false, true, false, 24400UL, vk => vk == VK_RCTRL || vk == VK_C);
        if (!s5c2.ClearHoldPreview || !s5c2.CancelTimers || eng.HoldHintShown)
            throw new InvalidOperationException("fsm check 5e: mid-preview chord must immediately clear preview");
        eng.ProcessKeyEvent(VK_C, 0x2E, false, false, true, 24450UL, onlyTargetDown);
        HotkeyStepResult s5u2 = eng.ProcessKeyEvent(VK_RCTRL, 0x1D, true, false, true, 24900UL, noneDown);
        if (s5u2.Events != null && s5u2.Events.Count > 0)
            throw new InvalidOperationException("fsm check 5f: mid-preview tainted release must be silent");
        checks++;

        // 6) Stale _otherDown self-healing (swallowed WM_KEYUP from UAC/lock screen) + stuck _targetDown recovery
        eng.ProcessKeyEvent(VK_A, 0x1E, false, true, false, 26000UL, vk => vk == VK_A);
        if (eng.OtherDownCount != 1) throw new InvalidOperationException("fsm check 6a: otherDown not recorded");
        // No WM_KEYUP for VK_A; physical state reports VK_A is UP -> pruned on RControl down!
        HotkeyStepResult s6d = eng.ProcessKeyEvent(VK_RCTRL, 0x1D, true, true, false, 26500UL, onlyTargetDown);
        if (eng.OtherDownCount != 0 || eng.ChordTainted || !s6d.ArmTimers)
            throw new InvalidOperationException("fsm check 6b: stale _otherDown self-heal failed");
        HotkeyStepResult s6u = eng.ProcessKeyEvent(VK_RCTRL, 0x1D, true, false, true, 26620UL, noneDown);
        if (s6u.Events == null || s6u.Events.Count != 1 || s6u.Events[0].Kind != "toggle")
            throw new InvalidOperationException("fsm check 6c: toggle after stale self-heal failed");
        // Stuck _targetDown when WM_KEYUP of target itself was lost -> timer sees physical UP and resets
        HotkeyStepResult s6td = eng.ProcessKeyEvent(VK_RCTRL, 0x1D, true, true, false, 27000UL, onlyTargetDown);
        HotkeyStepResult s6th = eng.OnHoldHintTimeout(s6td.TimerGen, 27250UL, noneDown);
        if (s6th.ShowHoldPreview || eng.TargetDown)
            throw new InvalidOperationException("fsm check 6d: stuck _targetDown recovery failed");
        checks++;

        // 7) holdCancelMs = 0 disables hold_cancel and timers while keeping tap_toggle intact; tight threshold keeps HoldHintMs < HoldCancelMs
        WinHotkeyEngine noHold = new WinHotkeyEngine(VK_RCTRL, false, 500, 0, 250, 180, false);
        if (noHold.HoldCancelMs != 0UL || noHold.HoldHintMs != 0UL)
            throw new InvalidOperationException("fsm check 7a: holdCancelMs=0 should disable timers");
        HotkeyStepResult s7d = noHold.ProcessKeyEvent(VK_RCTRL, 0x1D, true, true, false, 1000UL, onlyTargetDown);
        if (s7d.ArmTimers) throw new InvalidOperationException("fsm check 7b: disabled hold must not arm timers");
        HotkeyStepResult s7u = noHold.ProcessKeyEvent(VK_RCTRL, 0x1D, true, false, true, 2500UL, noneDown);
        if (s7u.Events != null && s7u.Events.Count > 0)
            throw new InvalidOperationException("fsm check 7c: disabled hold must ignore >tapMaxMs release");
        WinHotkeyEngine tightEng = new WinHotkeyEngine(VK_RCTRL, false, 50, 80, 250, 0, false);
        if (tightEng.TapMaxMs != 50UL || tightEng.HoldCancelMs != 80UL || tightEng.HoldHintMs != 40UL || tightEng.HoldHintMs >= tightEng.HoldCancelMs)
            throw new InvalidOperationException("fsm check 7d: tight HoldHintMs must be strictly < HoldCancelMs");
        checks++;

        // 8) PTT mode zero regression: immediate ptt_start, no hold timers, >800ms release -> ptt_stop, chord -> ptt_cancel
        WinHotkeyEngine ptt = new WinHotkeyEngine(VK_RCTRL, true, 500, 800, 250, 180, false);
        HotkeyStepResult p1 = ptt.ProcessKeyEvent(VK_RCTRL, 0x1D, true, true, false, 1000UL, onlyTargetDown);
        if (p1.ArmTimers || p1.Events == null || p1.Events.Count != 1 || p1.Events[0].Kind != "ptt_start")
            throw new InvalidOperationException("fsm check 8a: ptt_start mismatch");
        HotkeyStepResult p2 = ptt.ProcessKeyEvent(VK_RCTRL, 0x1D, true, false, true, 2500UL, noneDown);
        if (p2.Events == null || p2.Events.Count != 1 || p2.Events[0].Kind != "ptt_stop")
            throw new InvalidOperationException("fsm check 8b: ptt_stop mismatch");
        ptt.ProcessKeyEvent(VK_RCTRL, 0x1D, true, true, false, 3000UL, onlyTargetDown);
        HotkeyStepResult p3 = ptt.ProcessKeyEvent(VK_C, 0x2E, false, true, false, 3100UL, vk => vk == VK_RCTRL || vk == VK_C);
        if (p3.Events == null || p3.Events.Count != 1 || p3.Events[0].Kind != "ptt_cancel")
            throw new InvalidOperationException("fsm check 8c: ptt_cancel mismatch");
        ptt.ProcessKeyEvent(VK_C, 0x2E, false, false, true, 3150UL, onlyTargetDown);
        HotkeyStepResult p4 = ptt.ProcessKeyEvent(VK_RCTRL, 0x1D, true, false, true, 3200UL, noneDown);
        if (p4.Events != null && p4.Events.Count > 0)
            throw new InvalidOperationException("fsm check 8d: post-ptt_cancel release must be silent");
        checks++;

        return checks;
    }

    public static void RunPowerResumeSelfCheck() {
        const uint VK_RCTRL = 0xA3u;
        const uint VK_A = 0x41u;
        Func<uint, bool> onlyTargetDown = vk => vk == VK_RCTRL;
        Func<uint, bool> noneDown = vk => false;

        // 1) Stuck tap_toggle + hold preview + stale otherDown reset cleanly on power resume
        WinHotkeyEngine eng = new WinHotkeyEngine(VK_RCTRL, false, 500, 800, 250, 180, false);
        HotkeyStepResult d1 = eng.ProcessKeyEvent(VK_RCTRL, 0x1D, true, true, false, 1000UL, onlyTargetDown);
        HotkeyStepResult h1 = eng.OnHoldHintTimeout(d1.TimerGen, 1260UL, onlyTargetDown);
        if (!eng.TargetDown || !eng.HoldHintShown || !h1.ShowHoldPreview)
            throw new InvalidOperationException("power_resume check 1a: setup hold preview failed");
        eng.ProcessKeyEvent(VK_A, 0x1E, false, true, false, 1300UL, vk => vk == VK_RCTRL || vk == VK_A);
        if (eng.OtherDownCount != 1)
            throw new InvalidOperationException("power_resume check 1b: setup otherDown failed");

        HotkeyStepResult r1 = eng.ResetForPowerResume();
        if (eng.TargetDown || eng.PttActive || eng.ChordTainted || eng.HoldFired || eng.HoldHintShown || eng.OtherDownCount != 0)
            throw new InvalidOperationException("power_resume check 1c: engine state not fully reset");
        if (!r1.CancelTimers || !r1.ClearHoldPreview)
            throw new InvalidOperationException("power_resume check 1d: reset must cancel timers and clear preview");
        // Stale timer from pre-sleep gen must be ignored
        HotkeyStepResult staleCancel = eng.OnHoldCancelTimeout(d1.TimerGen, 2000UL, onlyTargetDown);
        if (staleCancel.Events != null && staleCancel.Events.Count > 0)
            throw new InvalidOperationException("power_resume check 1e: stale pre-sleep timer fired after reset");
        // Subsequent fresh tap works immediately
        eng.ProcessKeyEvent(VK_RCTRL, 0x1D, true, true, false, 3000UL, onlyTargetDown);
        HotkeyStepResult u1 = eng.ProcessKeyEvent(VK_RCTRL, 0x1D, true, false, true, 3120UL, noneDown);
        if (u1.Events == null || u1.Events.Count != 1 || u1.Events[0].Kind != "toggle")
            throw new InvalidOperationException("power_resume check 1f: post-resume toggle failed");

        // 2) Active PTT across sleep emits exactly one ptt_stop on power resume; subsequent key-up is silent
        WinHotkeyEngine ptt = new WinHotkeyEngine(VK_RCTRL, true, 500, 800, 250, 180, false);
        ptt.ProcessKeyEvent(VK_RCTRL, 0x1D, true, true, false, 1000UL, onlyTargetDown);
        if (!ptt.PttActive || !ptt.TargetDown)
            throw new InvalidOperationException("power_resume check 2a: ptt setup failed");
        HotkeyStepResult rp = ptt.ResetForPowerResume();
        if (ptt.PttActive || ptt.TargetDown || !rp.CancelTimers || !rp.ClearHoldPreview)
            throw new InvalidOperationException("power_resume check 2b: ptt state not cleared");
        if (rp.Events == null || rp.Events.Count != 1 || rp.Events[0].Kind != "ptt_stop")
            throw new InvalidOperationException("power_resume check 2c: active PTT must emit exactly one ptt_stop on resume");
        HotkeyStepResult rpUp = ptt.ProcessKeyEvent(VK_RCTRL, 0x1D, true, false, true, 1400UL, noneDown);
        if (rpUp.Events != null && rpUp.Events.Count > 0)
            throw new InvalidOperationException("power_resume check 2d: post-resume key-up must not re-emit ptt_stop");
        // Idle PTT emits zero events on resume
        HotkeyStepResult rpIdle = ptt.ResetForPowerResume();
        if (rpIdle.Events != null && rpIdle.Events.Count > 0)
            throw new InvalidOperationException("power_resume check 2e: idle PTT must not emit ptt_stop on resume");

        // 3) WM_POWERBROADCAST wParam filtering and debounce window (RESUMEAUTOMATIC + RESUMESUSPEND)
        if (!PowerResumeDebouncer.IsResumeWParam(new IntPtr(PowerResumeDebouncer.PBT_APMRESUMEAUTOMATIC)))
            throw new InvalidOperationException("power_resume check 3a: PBT_APMRESUMEAUTOMATIC not recognized");
        if (!PowerResumeDebouncer.IsResumeWParam(new IntPtr(PowerResumeDebouncer.PBT_APMRESUMESUSPEND)))
            throw new InvalidOperationException("power_resume check 3b: PBT_APMRESUMESUSPEND not recognized");
        if (PowerResumeDebouncer.IsResumeWParam(new IntPtr(0x0004)))
            throw new InvalidOperationException("power_resume check 3c: PBT_APMSUSPEND falsely recognized as resume");

        PowerResumeDebouncer db = new PowerResumeDebouncer(2000UL);
        if (!db.ShouldEmit(10000UL))
            throw new InvalidOperationException("power_resume check 3d: first resume must emit");
        // Press between duplicate wakes must NOT be wiped by debounced second wake
        eng.ProcessKeyEvent(VK_RCTRL, 0x1D, true, true, false, 10020UL, onlyTargetDown);
        if (db.ShouldEmit(10040UL))
            throw new InvalidOperationException("power_resume check 3e: duplicate resume within 40ms must be debounced");
        if (!eng.TargetDown)
            throw new InvalidOperationException("power_resume check 3e2: debounced wake must preserve active press");
        HotkeyStepResult afterDbUp = eng.ProcessKeyEvent(VK_RCTRL, 0x1D, true, false, true, 10120UL, noneDown);
        if (afterDbUp.Events == null || afterDbUp.Events.Count != 1 || afterDbUp.Events[0].Kind != "toggle")
            throw new InvalidOperationException("power_resume check 3e3: press across debounced wake must still toggle");
        if (db.ShouldEmit(11999UL))
            throw new InvalidOperationException("power_resume check 3f: resume at 1999ms must be debounced");
        if (!db.ShouldEmit(12000UL))
            throw new InvalidOperationException("power_resume check 3g: resume at 2000ms must emit");
    }

    public static void RunInitialSilenceTrackerSelfCheck() {
        if (ComputeSilencePeakThreshold(-50.0) != 104)
            throw new InvalidOperationException("silence check 0a: -50 dBFS threshold mismatch");
        if (ComputeSilencePeakThreshold(-200.0) != 1 || ComputeSilencePeakThreshold(10.0) != 32767)
            throw new InvalidOperationException("silence check 0b: clamp mismatch");

        byte[] zero50 = new byte[1600];
        byte[] low50 = new byte[1600];
        byte[] loud50 = new byte[1600];
        for (int i = 0; i < 1600; i += 2) {
            short lv = 20;
            low50[i] = (byte)(lv & 0xFF);
            low50[i + 1] = (byte)((lv >> 8) & 0xFF);
            short hv = 3000;
            loud50[i] = (byte)(hv & 0xFF);
            loud50[i + 1] = (byte)((hv >> 8) & 0xFF);
        }

        // 1) Skip initial 250ms loud key-bounce, then 2.0s all-zero triggers all_zero once;
        //    later low noise does not re-trigger low_level; 120ms speech emits active and latches forever.
        InitialSilenceTracker t1 = new InitialSilenceTracker(104, 16000);
        for (int i = 0; i < 5; i++) {
            if (t1.FeedPcm16(loud50, loud50.Length, false) != null)
                throw new InvalidOperationException("silence check 1a: initial 250ms must be ignored");
        }
        if (t1.IsLatched)
            throw new InvalidOperationException("silence check 1b: initial 250ms must not latch");
        string ev = null;
        for (int i = 0; i < 39; i++) {
            ev = t1.FeedPcm16(null, 1600, true);
            if (ev != null) throw new InvalidOperationException("silence check 1c: all_zero fired early at " + i);
        }
        ev = t1.FeedPcm16(zero50, zero50.Length, false);
        if (ev != "all_zero")
            throw new InvalidOperationException("silence check 1d: expected all_zero at 2.0s, got " + (ev ?? "null"));
        for (int i = 0; i < 100; i++) {
            if (t1.FeedPcm16(low50, low50.Length, false) != null)
                throw new InvalidOperationException("silence check 1e: low_level must not duplicate after all_zero");
        }
        // Short click (100ms < 120ms) must not latch
        if (t1.FeedPcm16(loud50, loud50.Length, false) != null || t1.FeedPcm16(loud50, loud50.Length, false) != null || t1.IsLatched)
            throw new InvalidOperationException("silence check 1f: 100ms click latched prematurely");
        // Third 50ms chunk reaches 150ms >= 120ms -> emits active and latches
        if (t1.FeedPcm16(loud50, loud50.Length, false) != "active" || !t1.IsLatched)
            throw new InvalidOperationException("silence check 1g: 120ms speech must emit active and latch");
        // Post-latch 20s silence must stay silent
        for (int i = 0; i < 400; i++) {
            if (t1.FeedPcm16(null, 1600, true) != null)
                throw new InvalidOperationException("silence check 1h: post-latch silence must never alert");
        }

        // 2) Tier 2 low_level fires at 5.0s (not 2.0s), then 120ms speech emits active
        InitialSilenceTracker t2 = new InitialSilenceTracker(104, 16000);
        for (int i = 0; i < 5; i++) t2.FeedPcm16(zero50, zero50.Length, false);
        for (int i = 0; i < 99; i++) {
            if (t2.FeedPcm16(low50, low50.Length, false) != null)
                throw new InvalidOperationException("silence check 2a: low_level fired early at " + i);
        }
        if (t2.FeedPcm16(low50, low50.Length, false) != "low_level")
            throw new InvalidOperationException("silence check 2b: expected low_level at 5.0s");
        t2.FeedPcm16(loud50, loud50.Length, false);
        t2.FeedPcm16(loud50, loud50.Length, false);
        if (t2.FeedPcm16(loud50, loud50.Length, false) != "active" || !t2.IsLatched)
            throw new InvalidOperationException("silence check 2c: speech after low_level must emit active");

        // 3) Normal immediate speech after 250ms latches silently (zero events ever)
        InitialSilenceTracker t3 = new InitialSilenceTracker(104, 16000);
        for (int i = 0; i < 8; i++) {
            if (t3.FeedPcm16(loud50, loud50.Length, false) != null)
                throw new InvalidOperationException("silence check 3a: normal speech emitted event");
        }
        if (!t3.IsLatched)
            throw new InvalidOperationException("silence check 3b: normal speech failed to latch");
        for (int i = 0; i < 120; i++) {
            if (t3.FeedPcm16(zero50, zero50.Length, false) != null)
                throw new InvalidOperationException("silence check 3c: pause after normal speech emitted event");
        }

        // 4) Subframe invariance (10ms vs 50ms vs odd-byte stream):
        //    250ms ignored + 40ms zero + 80ms short loud transient + 2.0s zero must NOT latch
        //    and MUST fire all_zero regardless of chunking (50ms, 10ms, or odd 13-byte slices).
        int totalMs = 250 + 40 + 80 + 2000;
        byte[] stream = new byte[totalMs * 32];
        for (int ms = 290; ms < 370; ms++) {
            int baseOff = ms * 32;
            for (int j = 0; j < 32; j += 2) {
                short hv = 3000;
                stream[baseOff + j] = (byte)(hv & 0xFF);
                stream[baseOff + j + 1] = (byte)((hv >> 8) & 0xFF);
            }
        }
        int[] chunkSizes = new int[] { 1600, 320, 13 };
        for (int ci = 0; ci < chunkSizes.Length; ci++) {
            int csz = chunkSizes[ci];
            InitialSilenceTracker ts = new InitialSilenceTracker(104, 16000);
            string got = null;
            for (int off = 0; off < stream.Length; off += csz) {
                int len = Math.Min(csz, stream.Length - off);
                byte[] part = new byte[len];
                Buffer.BlockCopy(stream, off, part, 0, len);
                string r = ts.FeedPcm16(part, len, false);
                if (r != null) {
                    if (got != null)
                        throw new InvalidOperationException("silence check 4a: duplicate event for chunk " + csz);
                    got = r;
                }
            }
            if (ts.IsLatched || got != "all_zero")
                throw new InvalidOperationException("silence check 4b: expected all_zero without latch for chunk " + csz + ", got " + (got ?? "null"));
        }

        // 5) Odd-byte low-level noise (0x0001) + silentFlag transitions must never shift 16-bit alignment
        InitialSilenceTracker t5 = new InitialSilenceTracker(104, 16000);
        byte[] oneNoise = new byte[3200]; // 100ms of sample value 1 (LE: 0x01, 0x00)
        for (int i = 0; i < oneNoise.Length; i += 2) {
            oneNoise[i] = 1;
            oneNoise[i + 1] = 0;
        }
        // Feed 1 byte first, then remaining 3199 bytes, then silentFlag 2.5s -> must NOT misalign to 0x0100 (256 >= 104)
        byte[] firstByte = new byte[] { oneNoise[0] };
        byte[] restNoise = new byte[oneNoise.Length - 1];
        Buffer.BlockCopy(oneNoise, 1, restNoise, 0, restNoise.Length);
        if (t5.FeedPcm16(firstByte, 1, false) != null)
            throw new InvalidOperationException("silence check 5a: 1-byte feed emitted");
        if (t5.FeedPcm16(restNoise, restNoise.Length, false) != null)
            throw new InvalidOperationException("silence check 5b: odd-aligned noise emitted");
        // Feed 250ms total ignored (already 100ms) + 200ms more odd-aligned low noise -> still not latched
        for (int i = 0; i < 4; i++) {
            byte[] p1 = new byte[15];
            byte[] p2 = new byte[oneNoise.Length - 15];
            Buffer.BlockCopy(oneNoise, 0, p1, 0, 15);
            Buffer.BlockCopy(oneNoise, 15, p2, 0, p2.Length);
            t5.FeedPcm16(p1, p1.Length, false);
            t5.FeedPcm16(p2, p2.Length, false);
        }
        if (t5.IsLatched)
            throw new InvalidOperationException("silence check 5c: odd-byte low noise misaligned and latched");
        // Now feed 199 bytes silentFlag + 63801 bytes silentFlag (= 64000 bytes = 2.0s) -> must fire all_zero
        string ev5 = t5.FeedPcm16(null, 199, true);
        if (ev5 != null)
            throw new InvalidOperationException("silence check 5d: silentFlag fired early");
        ev5 = t5.FeedPcm16(null, 64000 - 199, true);
        if (ev5 != "all_zero")
            throw new InvalidOperationException("silence check 5e: expected all_zero after odd silentFlag, got " + (ev5 ?? "null"));
    }

    public static void RunTransportFramingSelfCheck() {
        using (StringReader sr = new StringReader("{\"cmd\":\"ping\"}\n{\"cmd\":\"hud\"}\r\n\n{\"cmd\":\"truncated")) {
            if (ReadCompleteLine(sr) != "{\"cmd\":\"ping\"}")
                throw new InvalidOperationException("ReadCompleteLine LF mismatch");
            if (ReadCompleteLine(sr) != "{\"cmd\":\"hud\"}")
                throw new InvalidOperationException("ReadCompleteLine CRLF mismatch");
            if (ReadCompleteLine(sr) != "")
                throw new InvalidOperationException("ReadCompleteLine empty line mismatch");
            if (ReadCompleteLine(sr) != null)
                throw new InvalidOperationException("ReadCompleteLine must discard truncated EOF fragment");
        }
        if (!IsValidBridgeAuthToken("0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"))
            throw new InvalidOperationException("IsValidBridgeAuthToken rejected valid 64-hex token");
        if (IsValidBridgeAuthToken("") || IsValidBridgeAuthToken("short") || IsValidBridgeAuthToken("zzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzz"))
            throw new InvalidOperationException("IsValidBridgeAuthToken accepted invalid token");
    }

    public static int RunHeadlessSelfCheck(out int hotkeyFsmChecks) {
        if (ResolveKeyName("RControl") != 0xA3u) throw new InvalidOperationException("ResolveKeyName RControl failed");
        if (ResolveKeyName("RAlt") != 0xA5u) throw new InvalidOperationException("ResolveKeyName RAlt failed");
        if (ResolveKeyName("F13") != 0x7Cu) throw new InvalidOperationException("ResolveKeyName F13 failed");
        if (ResolveKeyName("0x7B") != 0x7Bu) throw new InvalidOperationException("ResolveKeyName 0x7B failed");

        INPUT[] cv = BuildPasteChordInputs("ctrl_v");
        if (cv == null || cv.Length != 4 || cv[0].u.ki.wVk != 0xA2 || cv[1].u.ki.wVk != 0x56 || cv[2].u.ki.wVk != 0x56 || cv[3].u.ki.wVk != 0xA2)
            throw new InvalidOperationException("BuildPasteChordInputs ctrl_v vk mismatch");
        if ((cv[0].u.ki.dwFlags & KEYEVENTF_KEYUP) != 0 || (cv[1].u.ki.dwFlags & KEYEVENTF_KEYUP) != 0 || (cv[2].u.ki.dwFlags & KEYEVENTF_KEYUP) == 0 || (cv[3].u.ki.dwFlags & KEYEVENTF_KEYUP) == 0)
            throw new InvalidOperationException("BuildPasteChordInputs ctrl_v flags mismatch");

        INPUT[] csv = BuildPasteChordInputs("ctrl_shift_v");
        if (csv == null || csv.Length != 6 || csv[0].u.ki.wVk != 0xA2 || csv[1].u.ki.wVk != 0xA0 || csv[2].u.ki.wVk != 0x56 || csv[3].u.ki.wVk != 0x56 || csv[4].u.ki.wVk != 0xA0 || csv[5].u.ki.wVk != 0xA2)
            throw new InvalidOperationException("BuildPasteChordInputs ctrl_shift_v mismatch");

        INPUT[] si = BuildPasteChordInputs("shift_insert");
        if (si == null || si.Length != 4 || si[0].u.ki.wVk != 0xA0 || si[1].u.ki.wVk != 0x2D || si[2].u.ki.wVk != 0x2D || si[3].u.ki.wVk != 0xA0)
            throw new InvalidOperationException("BuildPasteChordInputs shift_insert vk mismatch");
        if ((si[1].u.ki.dwFlags & KEYEVENTF_EXTENDEDKEY) == 0 || (si[2].u.ki.dwFlags & KEYEVENTF_EXTENDEDKEY) == 0 || (si[2].u.ki.dwFlags & KEYEVENTF_KEYUP) == 0)
            throw new InvalidOperationException("BuildPasteChordInputs shift_insert extended flags mismatch");

        if (ClassifySendInputResult(4u, 4u) != "ok")
            throw new InvalidOperationException("ClassifySendInputResult ok mismatch");
        if (ClassifySendInputResult(2u, 4u) != "send_input_partial")
            throw new InvalidOperationException("ClassifySendInputResult partial mismatch");
        if (ClassifySendInputResult(0u, 4u) != "send_input_failed")
            throw new InvalidOperationException("ClassifySendInputResult zero mismatch");
        if (ClassifySendInputResult(0u, 0u) != "send_input_failed")
            throw new InvalidOperationException("ClassifySendInputResult empty mismatch");

        if (!IsWindowsPasteShortcutDown(0x56u, true, false, false, false))
            throw new InvalidOperationException("IsWindowsPasteShortcutDown Ctrl+V failed");
        if (!IsWindowsPasteShortcutDown(0x56u, true, true, false, false))
            throw new InvalidOperationException("IsWindowsPasteShortcutDown Ctrl+Shift+V failed");
        if (!IsWindowsPasteShortcutDown(0x2Du, false, true, false, false))
            throw new InvalidOperationException("IsWindowsPasteShortcutDown Shift+Insert failed");
        if (IsWindowsPasteShortcutDown(0x56u, true, false, true, false))
            throw new InvalidOperationException("IsWindowsPasteShortcutDown AltGr+V must be rejected");
        if (IsWindowsPasteShortcutDown(0x56u, true, false, false, true))
            throw new InvalidOperationException("IsWindowsPasteShortcutDown Ctrl+Win+V must be rejected");
        if (IsWindowsPasteShortcutDown(0x56u, false, false, false, true))
            throw new InvalidOperationException("IsWindowsPasteShortcutDown Win+V must be rejected");
        if (IsWindowsPasteShortcutDown(0x56u, false, false, false, false))
            throw new InvalidOperationException("IsWindowsPasteShortcutDown bare V must be rejected");
        if (IsWindowsPasteShortcutDown(0x2Du, false, false, false, false))
            throw new InvalidOperationException("IsWindowsPasteShortcutDown bare Insert must be rejected");
        if (IsWindowsPasteShortcutDown(0x2Du, true, true, false, false))
            throw new InvalidOperationException("IsWindowsPasteShortcutDown Ctrl+Shift+Insert must be rejected");
        if (!PowerResumeDebouncer.IsSessionInactiveWParam(new IntPtr(PowerResumeDebouncer.WTS_SESSION_LOCK)) || !PowerResumeDebouncer.IsSessionInactiveWParam(new IntPtr(PowerResumeDebouncer.WTS_CONSOLE_DISCONNECT)) || !PowerResumeDebouncer.IsSessionInactiveWParam(new IntPtr(PowerResumeDebouncer.WTS_REMOTE_DISCONNECT)) || PowerResumeDebouncer.IsSessionInactiveWParam(new IntPtr(PowerResumeDebouncer.WTS_SESSION_UNLOCK)))
            throw new InvalidOperationException("IsSessionInactiveWParam matrix failed");
        if (!PowerResumeDebouncer.IsSessionUnlockWParam(new IntPtr(PowerResumeDebouncer.WTS_SESSION_UNLOCK)) || PowerResumeDebouncer.IsSessionUnlockWParam(new IntPtr(PowerResumeDebouncer.WTS_SESSION_LOCK)) || PowerResumeDebouncer.IsSessionUnlockWParam(new IntPtr(0)))
            throw new InvalidOperationException("IsSessionUnlockWParam matrix failed");
        PowerBroadcastWindow pbWin = new PowerBroadcastWindow();
        bool hadPowerHandle = false;
        try {
            if (pbWin.Handle == IntPtr.Zero)
                throw new InvalidOperationException("PowerBroadcastWindow failed to create handle");
            Version osVer = Environment.OSVersion.Version;
            bool expectSuspendResumeApi = (osVer.Major > 6) || (osVer.Major == 6 && osVer.Minor >= 2);
            if (expectSuspendResumeApi && pbWin.PowerNotifyHandle == IntPtr.Zero)
                throw new InvalidOperationException("PowerBroadcastWindow failed to register suspend/resume notification");
            hadPowerHandle = (pbWin.PowerNotifyHandle != IntPtr.Zero);
        } finally {
            pbWin.DestroyHandle();
        }
        if (pbWin.PowerNotifyHandle != IntPtr.Zero)
            throw new InvalidOperationException("PowerBroadcastWindow did not clear power notify handle on DestroyHandle");
        if (hadPowerHandle && !pbWin.PowerNotifyUnregistered)
            throw new InvalidOperationException("PowerBroadcastWindow failed to unregister suspend/resume notification");

        string segIcon, segMain, segHint; bool segSp;
        SplitHudSegments("\u25CF \u5F55\u97F3\u4E2D\u2026 (\u6309\u53F3 Ctrl \u7ED3\u675F)", out segIcon, out segMain, out segHint, out segSp);
        if (segIcon != "\u25CF" || segMain != "\u5F55\u97F3\u4E2D\u2026" || segHint != "(\u6309\u53F3 Ctrl \u7ED3\u675F)" || !segSp)
            throw new InvalidOperationException("SplitHudSegments mismatch");
        if (FormatRecordingDuration(5) != "5s" || FormatRecordingDuration(65) != "1m 05s")
            throw new InvalidOperationException("FormatRecordingDuration mismatch");
        if (CountdownHintSlotTemplate(9, false) != "(auto-finish in 8s)" || CountdownHintSlotTemplate(12, false) != "(auto-finish in 88s)")
            throw new InvalidOperationException("CountdownHintSlotTemplate mismatch");

        byte[] zeros = new byte[640];
        if (ComputePcm16RmsLevel(zeros, 640) != 0f)
            throw new InvalidOperationException("ComputePcm16RmsLevel zero mismatch");
        byte[] loud = new byte[640];
        for (int i = 0; i < loud.Length; i += 2) {
            short sv = (short)(((i / 2) % 2 == 0) ? 6000 : -6000);
            loud[i] = (byte)(sv & 0xFF);
            loud[i + 1] = (byte)((sv >> 8) & 0xFF);
        }
        if (ComputePcm16RmsLevel(loud, 640) <= 0.5f)
            throw new InvalidOperationException("ComputePcm16RmsLevel loud mismatch");
        byte[] wav = BuildPcm16MonoWav(loud, 640, 16000);
        if (wav == null || wav.Length != 44 + 640 || Encoding.ASCII.GetString(wav, 0, 4) != "RIFF" || Encoding.ASCII.GetString(wav, 8, 4) != "WAVE")
            throw new InvalidOperationException("BuildPcm16MonoWav header mismatch");

        if (ComputeMaxDurationMs(0.0) != 0L || ComputeMaxDurationMs(-5.0) != 0L || ComputeMaxDurationMs(double.NaN) != 0L || ComputeMaxDurationMs(double.PositiveInfinity) != 0L)
            throw new InvalidOperationException("ComputeMaxDurationMs disabled/invalid mismatch");
        if (ComputeMaxDurationMs(600.0) != 600000L || ComputeMaxDurationMs(0.05) != 50L)
            throw new InvalidOperationException("ComputeMaxDurationMs valid mismatch");
        long swFreq = System.Diagnostics.Stopwatch.Frequency;
        if (ShouldEmitRecMaxDuration(1000L, 1000L + swFreq * 60L, 0L, false))
            throw new InvalidOperationException("ShouldEmitRecMaxDuration must stay false when disabled");
        if (ShouldEmitRecMaxDuration(1000L, 1000L + swFreq * 59L, 60000L, false))
            throw new InvalidOperationException("ShouldEmitRecMaxDuration fired early at 59s");
        if (!ShouldEmitRecMaxDuration(1000L, 1000L + swFreq * 60L, 60000L, false))
            throw new InvalidOperationException("ShouldEmitRecMaxDuration did not fire at 60s");
        if (ShouldEmitRecMaxDuration(1000L, 1000L + swFreq * 61L, 60000L, true))
            throw new InvalidOperationException("ShouldEmitRecMaxDuration fired twice");

        RunClipStateSelfCheck();
        RunStoppedRecSlotSelfCheck();
        RunPendingRecStartSelfCheck();
        RunWasapiStartupReopenSelfCheck();
        RunInitialSilenceTrackerSelfCheck();
        RunToastSingleSlotSelfCheck();
        RunPowerResumeSelfCheck();
        RunTransportFramingSelfCheck();
        hotkeyFsmChecks = RunHotkeyFsmSelfCheck();
        return RunHudLayoutSelfCheck();
    }
    public static int RunHeadlessSelfCheck() {
        int unused;
        return RunHeadlessSelfCheck(out unused);
    }
}
