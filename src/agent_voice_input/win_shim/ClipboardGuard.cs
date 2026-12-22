using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
using System.Text;
using System.Windows.Forms;

public static partial class VoiceWinShim {
    private const uint CF_DIB = 8u, CF_UNICODETEXT = 13u, CF_HDROP = 15u, CF_DIBV5 = 17u, GMEM_MOVEABLE = 0x0002u, GMEM_ZEROINIT = 0x0040u;
    public const int MaxClipSnapshotBytes = 10 * 1024 * 1024;
    private const int ClipRestoreDelayMs = 1200, ClipRestoreRetryDelayMs = 60, MaxClipRestoreRetries = 3;
    private static readonly byte[] DwordZeroBytes = new byte[4];
    private static IntPtr _clipHwnd = IntPtr.Zero;
    private static System.Windows.Forms.Timer _clipRestoreTimer = null;
    private static bool _clipFormatsReady = false;
    private static uint _fmtExcludeMonitor = 0u, _fmtCanHistory = 0u, _fmtCanCloud = 0u, _fmtViewerIgnore = 0u, _fmtViewerIgnoreSpaced = 0u, _fmtAviTransient = 0u, _fmtAviRestored = 0u, _fmtPng = 0u, _fmtHtml = 0u, _fmtRtf = 0u;

    private enum SnapKind { ClearOnly, SensitiveClearOnly, Data, Unrestorable }
    private enum ClipReadStatus { Missing, Ok, Oversize }

    private sealed class ClipEntry {
        public readonly uint Format;
        public readonly byte[] Data;
        public ClipEntry(uint fmt, byte[] data) { Format = fmt; Data = data; }
    }

    private sealed class ClipSnap {
        public static readonly ClipSnap ClearOnly = new ClipSnap(SnapKind.ClearOnly, null, false);
        public static readonly ClipSnap SensitiveClearOnly = new ClipSnap(SnapKind.SensitiveClearOnly, null, false);
        public static readonly ClipSnap Unrestorable = new ClipSnap(SnapKind.Unrestorable, null, false);
        public readonly SnapKind Kind;
        public readonly List<ClipEntry> Entries;
        public readonly bool IsPlainFallback;
        private ClipSnap(SnapKind kind, List<ClipEntry> entries, bool isPlainFallback) { Kind = kind; Entries = entries; IsPlainFallback = isPlainFallback; }
        public static ClipSnap Data(List<ClipEntry> entries, bool isPlainFallback = false) { return new ClipSnap(SnapKind.Data, entries, isPlainFallback); }
    }

    private sealed class ClipGuardState {
        public ClipSnap SavedClip = null;
        public uint ExpectedSeq = 0u;
        public ulong NextToken = 0UL;
        public ulong ExpectedToken = 0UL;
        public int RetryCount = 0;
        public bool RestorePending = false;
        public uint CurrentFallbackId = 0u;
        public uint CurrentFallbackSeq = 0u;
        public uint SavedFallbackId = 0u;
        public readonly uint[] ConsumedFallbackIds = new uint[8];
        public int ConsumedFallbackCursor = 0;
    }

    private interface IClipStore {
        uint SequenceNumber { get; }
        uint FormatExcludeMonitor { get; }
        uint FormatCanHistory { get; }
        uint FormatCanCloud { get; }
        uint FormatViewerIgnore { get; }
        uint FormatViewerIgnoreSpaced { get; }
        uint FormatAviTransient { get; }
        uint FormatAviRestored { get; }
        uint FormatPng { get; }
        uint FormatHtml { get; }
        uint FormatRtf { get; }
        bool IsOwnerHung();
        bool IsOwnedBySelf();
        bool Open();
        void Close();
        bool IsEmptyWhenOpen();
        bool HasFormatWhenOpen(uint fmt);
        ClipReadStatus ReadFormatBytesWhenOpen(uint fmt, int maxBytes, out byte[] data);
        bool EmptyWhenOpen();
        bool SetFormatBytesWhenOpen(uint fmt, byte[] data);
    }

    private static void EnsureClipFormats() {
        if (_clipFormatsReady) return;
        _fmtExcludeMonitor = RegisterClipboardFormat("ExcludeClipboardContentFromMonitorProcessing");
        _fmtCanHistory = RegisterClipboardFormat("CanIncludeInClipboardHistory");
        _fmtCanCloud = RegisterClipboardFormat("CanUploadToCloudClipboard");
        _fmtViewerIgnore = RegisterClipboardFormat("ClipboardViewerIgnore");
        _fmtViewerIgnoreSpaced = RegisterClipboardFormat("Clipboard Viewer Ignore");
        _fmtAviTransient = RegisterClipboardFormat("AgentVoiceInputTransient");
        _fmtAviRestored = RegisterClipboardFormat("AgentVoiceInputRestored");
        _fmtPng = RegisterClipboardFormat("PNG");
        _fmtHtml = RegisterClipboardFormat("HTML Format");
        _fmtRtf = RegisterClipboardFormat("Rich Text Format");
        _clipFormatsReady = true;
    }

    private static IntPtr EnsureClipHwnd() {
        if (_clipHwnd == IntPtr.Zero) {
            try { _clipHwnd = CreateWindowEx(0u, "STATIC", "", 0u, 0, 0, 0, 0, new IntPtr(-3), IntPtr.Zero, IntPtr.Zero, IntPtr.Zero); } catch { _clipHwnd = IntPtr.Zero; }
        }
        return _clipHwnd;
    }

    private sealed class Win32ClipStore : IClipStore {
        public uint SequenceNumber { get { return GetClipboardSequenceNumber(); } }
        public uint FormatExcludeMonitor { get { EnsureClipFormats(); return _fmtExcludeMonitor; } }
        public uint FormatCanHistory { get { EnsureClipFormats(); return _fmtCanHistory; } }
        public uint FormatCanCloud { get { EnsureClipFormats(); return _fmtCanCloud; } }
        public uint FormatViewerIgnore { get { EnsureClipFormats(); return _fmtViewerIgnore; } }
        public uint FormatViewerIgnoreSpaced { get { EnsureClipFormats(); return _fmtViewerIgnoreSpaced; } }
        public uint FormatAviTransient { get { EnsureClipFormats(); return _fmtAviTransient; } }
        public uint FormatAviRestored { get { EnsureClipFormats(); return _fmtAviRestored; } }
        public uint FormatPng { get { EnsureClipFormats(); return _fmtPng; } }
        public uint FormatHtml { get { EnsureClipFormats(); return _fmtHtml; } }
        public uint FormatRtf { get { EnsureClipFormats(); return _fmtRtf; } }

        public bool IsOwnerHung() {
            IntPtr owner = GetClipboardOwner();
            return (owner != IntPtr.Zero) && (owner != _clipHwnd) && IsHungAppWindow(owner);
        }

        public bool IsOwnedBySelf() {
            return (_clipHwnd != IntPtr.Zero) && (GetClipboardOwner() == _clipHwnd);
        }

        public bool Open() {
            IntPtr hwnd = EnsureClipHwnd();
            if (hwnd == IntPtr.Zero) return false;
            return OpenClipboard(hwnd);
        }

        public void Close() { CloseClipboard(); }
        public bool IsEmptyWhenOpen() { return EnumClipboardFormats(0u) == 0u; }
        public bool HasFormatWhenOpen(uint fmt) { return (fmt != 0u) && IsClipboardFormatAvailable(fmt); }

        public ClipReadStatus ReadFormatBytesWhenOpen(uint fmt, int maxBytes, out byte[] data) {
            data = null;
            IntPtr hMem = GetClipboardData(fmt);
            if (hMem == IntPtr.Zero) return ClipReadStatus.Missing;
            ulong sz = (ulong)GlobalSize(hMem);
            if (sz == 0UL) return ClipReadStatus.Missing;
            if (sz > (ulong)maxBytes) return ClipReadStatus.Oversize;
            IntPtr ptr = GlobalLock(hMem);
            if (ptr == IntPtr.Zero) return ClipReadStatus.Missing;
            try {
                data = new byte[(int)sz];
                Marshal.Copy(ptr, data, 0, (int)sz);
                return ClipReadStatus.Ok;
            } finally {
                GlobalUnlock(hMem);
            }
        }

        public bool EmptyWhenOpen() { return EmptyClipboard(); }

        public bool SetFormatBytesWhenOpen(uint fmt, byte[] data) {
            if (fmt == 0u || data == null) return false;
            int len = data.Length;
            IntPtr hMem = GlobalAlloc(GMEM_MOVEABLE | GMEM_ZEROINIT, new UIntPtr((uint)Math.Max(1, len)));
            if (hMem == IntPtr.Zero) return false;
            bool transferred = false;
            try {
                IntPtr ptr = GlobalLock(hMem);
                if (ptr == IntPtr.Zero) return false;
                try {
                    if (len > 0) Marshal.Copy(data, 0, ptr, len);
                } finally {
                    GlobalUnlock(hMem);
                }
                if (SetClipboardData(fmt, hMem) != IntPtr.Zero) {
                    transferred = true;
                    return true;
                }
                return false;
            } finally {
                if (!transferred) GlobalFree(hMem);
            }
        }
    }

    private static readonly ClipGuardState _clipState = new ClipGuardState();
    private static readonly Win32ClipStore _win32ClipStore = new Win32ClipStore();

    public static byte[] EncodeUnicodeClipBytes(string s) {
        byte[] body = Encoding.Unicode.GetBytes(s ?? "");
        byte[] raw = new byte[body.Length + 2];
        if (body.Length > 0) Buffer.BlockCopy(body, 0, raw, 0, body.Length);
        return raw;
    }

    public static string DecodeUnicodeClipBytes(byte[] raw) {
        if (raw == null || raw.Length == 0) return "";
        int evenLen = raw.Length - (raw.Length % 2);
        int end = 0;
        while (end + 1 < evenLen && !(raw[end] == 0 && raw[end + 1] == 0)) end += 2;
        return (end > 0) ? Encoding.Unicode.GetString(raw, 0, end) : "";
    }

    private static bool HasMatchingTransientTokenWhenOpen(IClipStore store, ulong token) {
        if (token == 0UL || store.FormatAviTransient == 0u || !store.HasFormatWhenOpen(store.FormatAviTransient)) return false;
        byte[] raw;
        ClipReadStatus st = store.ReadFormatBytesWhenOpen(store.FormatAviTransient, 64, out raw);
        if (st != ClipReadStatus.Ok || raw == null || raw.Length < 8) return false;
        return BitConverter.ToUInt64(raw, 0) == token;
    }

    private static ClipSnap CaptureOpenClip(IClipStore store, Func<bool> isDeadlineExceededFn = null) {
        if (store.IsEmptyWhenOpen()) return ClipSnap.ClearOnly;
        if (store.FormatViewerIgnore != 0u && store.HasFormatWhenOpen(store.FormatViewerIgnore)) return ClipSnap.SensitiveClearOnly;
        if (store.FormatViewerIgnoreSpaced != 0u && store.HasFormatWhenOpen(store.FormatViewerIgnoreSpaced)) return ClipSnap.SensitiveClearOnly;
        if (store.FormatAviTransient != 0u && store.HasFormatWhenOpen(store.FormatAviTransient)) return ClipSnap.Unrestorable;
        bool isOwnRestored = (store.FormatAviRestored != 0u) && store.HasFormatWhenOpen(store.FormatAviRestored);
        if (!isOwnRestored && store.FormatExcludeMonitor != 0u && store.HasFormatWhenOpen(store.FormatExcludeMonitor)) return ClipSnap.SensitiveClearOnly;
        uint imgDibFmt = store.HasFormatWhenOpen(CF_DIBV5) ? CF_DIBV5 : CF_DIB;
        uint[] whitelist = new uint[] { CF_UNICODETEXT, store.FormatHtml, store.FormatRtf, store.FormatPng, imgDibFmt, CF_HDROP };
        List<ClipEntry> entries = new List<ClipEntry>(whitelist.Length);
        long totalBytes = 0L;
        for (int i = 0; i < whitelist.Length; i++) {
            if (isDeadlineExceededFn != null && isDeadlineExceededFn()) return ClipSnap.Unrestorable;
            uint fmt = whitelist[i];
            if (fmt == 0u || !store.HasFormatWhenOpen(fmt)) continue;
            byte[] data;
            ClipReadStatus st = store.ReadFormatBytesWhenOpen(fmt, MaxClipSnapshotBytes, out data);
            if (st == ClipReadStatus.Oversize) return ClipSnap.Unrestorable;
            if (st == ClipReadStatus.Ok && data != null && data.Length > 0) {
                if (totalBytes + (long)data.Length > (long)MaxClipSnapshotBytes) return ClipSnap.Unrestorable;
                totalBytes += (long)data.Length;
                entries.Add(new ClipEntry(fmt, data));
            }
        }
        return (entries.Count > 0) ? ClipSnap.Data(entries) : ClipSnap.Unrestorable;
    }

    private static void WriteExcludeMarkersWhenOpen(IClipStore store) {
        if (store.FormatExcludeMonitor != 0u) store.SetFormatBytesWhenOpen(store.FormatExcludeMonitor, DwordZeroBytes);
        if (store.FormatCanHistory != 0u) store.SetFormatBytesWhenOpen(store.FormatCanHistory, DwordZeroBytes);
        if (store.FormatCanCloud != 0u) store.SetFormatBytesWhenOpen(store.FormatCanCloud, DwordZeroBytes);
    }

    private static void RestoreSnapDataWhenOpen(IClipStore store, ClipSnap snap) {
        if (snap == null || snap.Kind != SnapKind.Data || snap.Entries == null) return;
        if (snap.IsPlainFallback) {
            for (int i = 0; i < snap.Entries.Count; i++) {
                ClipEntry e = snap.Entries[i];
                if (e.Format == CF_UNICODETEXT) {
                    store.SetFormatBytesWhenOpen(CF_UNICODETEXT, e.Data);
                    break;
                }
            }
            return;
        }
        for (int i = 0; i < snap.Entries.Count; i++) {
            ClipEntry e = snap.Entries[i];
            store.SetFormatBytesWhenOpen(e.Format, e.Data);
        }
        WriteExcludeMarkersWhenOpen(store);
        if (store.FormatAviRestored != 0u) store.SetFormatBytesWhenOpen(store.FormatAviRestored, DwordZeroBytes);
    }

    private static void RecordConsumedFallbackIdCore(ClipGuardState st, uint id) {
        if (id == 0u) return;
        for (int i = 0; i < st.ConsumedFallbackIds.Length; i++) {
            if (st.ConsumedFallbackIds[i] == id) return;
        }
        st.ConsumedFallbackIds[st.ConsumedFallbackCursor] = id;
        st.ConsumedFallbackCursor = (st.ConsumedFallbackCursor + 1) % st.ConsumedFallbackIds.Length;
    }

    private static void RecordPhysicalPasteShortcutCore(ClipGuardState st, IClipStore store) {
        if (st.CurrentFallbackId == 0u) return;
        uint curSeq = store.SequenceNumber;
        if (curSeq == st.CurrentFallbackSeq && store.IsOwnedBySelf()) {
            RecordConsumedFallbackIdCore(st, st.CurrentFallbackId);
            st.CurrentFallbackId = 0u;
            st.CurrentFallbackSeq = 0u;
        }
    }

    private static uint GetActiveFallbackIdCore(ClipGuardState st, IClipStore store) {
        if (st.CurrentFallbackId == 0u) return 0u;
        if (store.SequenceNumber == st.CurrentFallbackSeq && store.IsOwnedBySelf()) return st.CurrentFallbackId;
        st.CurrentFallbackId = 0u;
        st.CurrentFallbackSeq = 0u;
        return 0u;
    }

    private static uint[] GetConsumedFallbackIdsSnapshotCore(ClipGuardState st) {
        List<uint> ids = new List<uint>(st.ConsumedFallbackIds.Length);
        int len = st.ConsumedFallbackIds.Length;
        int start = st.ConsumedFallbackCursor;
        for (int i = 0; i < len; i++) {
            uint v = st.ConsumedFallbackIds[(start + i) % len];
            if (v != 0u) ids.Add(v);
        }
        return ids.ToArray();
    }

    private static void CancelClipRestoreCore(ClipGuardState st, Action stopTimerFn) {
        if (stopTimerFn != null) stopTimerFn();
        st.RestorePending = false;
        st.ExpectedSeq = 0u;
        st.ExpectedToken = 0UL;
        st.RetryCount = 0;
        st.SavedClip = null;
        st.SavedFallbackId = 0u;
    }

    private static void ArmPendingClipRestoreCore(ClipGuardState st, Action armTimerFn) {
        if (st.RestorePending && armTimerFn != null) armTimerFn();
    }

    private static bool PromotePendingRestoreToClearOnlyCore(ClipGuardState st, uint targetFallbackId) {
        if (targetFallbackId == 0u || !st.RestorePending || st.SavedClip == null) return false;
        if (st.SavedClip.IsPlainFallback && st.SavedFallbackId == targetFallbackId) {
            st.SavedClip = ClipSnap.ClearOnly;
            st.SavedFallbackId = 0u;
            return true;
        }
        return false;
    }

    private static bool IsCurrentTransientClipOwnedCore(ClipGuardState st, IClipStore store) {
        return (st.ExpectedToken != 0UL) && (st.ExpectedSeq != 0u) && store.IsOwnedBySelf() && (store.SequenceNumber == st.ExpectedSeq);
    }

    private static bool WriteClipTextCore(ClipGuardState st, IClipStore store, string text, bool transientForPaste, Action stopTimerFn, Func<bool> isDeadlineExceededFn, bool requireOwnedTransient, uint clearAfterPasteIfFallbackId, bool requireRestorableSnapshot, out uint verifiedPersistentSeq, out string failReason) {
        verifiedPersistentSeq = 0u;
        failReason = "";
        if (isDeadlineExceededFn != null && isDeadlineExceededFn()) {
            failReason = "paste_deadline_exceeded";
            return false;
        }
        if (!transientForPaste) {
            if (requireOwnedTransient && !IsCurrentTransientClipOwnedCore(st, store)) {
                CancelClipRestoreCore(st, stopTimerFn);
                failReason = "clipboard_changed";
                return false;
            }
            byte[] persistBytes = string.IsNullOrEmpty(text) ? null : EncodeUnicodeClipBytes(text);
            if (!store.Open()) {
                failReason = "clipboard_open_failed";
                return false;
            }
            bool wrotePersistOk = false;
            try {
                if (isDeadlineExceededFn != null && isDeadlineExceededFn()) {
                    failReason = "paste_deadline_exceeded";
                    return false;
                }
                if (requireOwnedTransient && !IsCurrentTransientClipOwnedCore(st, store)) {
                    CancelClipRestoreCore(st, stopTimerFn);
                    failReason = "clipboard_changed";
                    return false;
                }
                if (!store.EmptyWhenOpen()) {
                    failReason = "clipboard_failed";
                    return false;
                }
                if (persistBytes != null && !store.SetFormatBytesWhenOpen(CF_UNICODETEXT, persistBytes)) {
                    if (st.RestorePending && st.SavedClip != null) {
                        RestoreSnapDataWhenOpen(store, st.SavedClip);
                    }
                    CancelClipRestoreCore(st, stopTimerFn);
                    st.CurrentFallbackId = 0u;
                    st.CurrentFallbackSeq = 0u;
                    failReason = "clipboard_set_failed";
                    return false;
                }
                CancelClipRestoreCore(st, stopTimerFn);
                st.CurrentFallbackId = 0u;
                st.CurrentFallbackSeq = 0u;
                wrotePersistOk = true;
            } finally {
                store.Close();
            }
            if (wrotePersistOk && persistBytes != null) {
                uint seqAfter = store.SequenceNumber;
                if (seqAfter != 0u && store.IsOwnedBySelf() && store.SequenceNumber == seqAfter) {
                    st.CurrentFallbackId = seqAfter;
                    st.CurrentFallbackSeq = seqAfter;
                    verifiedPersistentSeq = seqAfter;
                }
            }
            return wrotePersistOk;
        }
        byte[] transientBytes = EncodeUnicodeClipBytes(text ?? "");
        bool preHung = store.IsOwnerHung();
        if (!store.Open()) {
            failReason = "clipboard_open_failed";
            return false;
        }
        ClipSnap nextSnap = null;
        uint nextSavedFallbackId = 0u;
        uint recoveredPlainFallbackId = 0u;
        ulong myToken = 0UL;
        bool wroteOk = false;
        bool clearedClip = false;
        try {
            try {
                uint preSeq = store.SequenceNumber;
                bool reuseExisting = st.RestorePending && (preSeq == st.ExpectedSeq) && HasMatchingTransientTokenWhenOpen(store, st.ExpectedToken);
                if (reuseExisting) {
                    nextSnap = st.SavedClip;
                    nextSavedFallbackId = st.SavedFallbackId;
                } else {
                    if ((st.CurrentFallbackId != 0u) && (preSeq == st.CurrentFallbackSeq) && store.IsOwnedBySelf()) {
                        byte[] fbBytes;
                        if (store.ReadFormatBytesWhenOpen(CF_UNICODETEXT, MaxClipSnapshotBytes, out fbBytes) == ClipReadStatus.Ok && fbBytes != null && fbBytes.Length > 0) {
                            nextSnap = ClipSnap.Data(new List<ClipEntry> { new ClipEntry(CF_UNICODETEXT, fbBytes) }, true);
                            nextSavedFallbackId = st.CurrentFallbackId;
                        }
                    }
                    if (nextSnap == null) {
                        nextSnap = (preHung || store.IsOwnerHung()) ? ClipSnap.Unrestorable : CaptureOpenClip(store, isDeadlineExceededFn);
                    }
                }
            } catch {
                nextSnap = ClipSnap.Unrestorable;
                nextSavedFallbackId = 0u;
            }
            if (isDeadlineExceededFn != null && isDeadlineExceededFn()) {
                failReason = "paste_deadline_exceeded";
                return false;
            }
            if (requireRestorableSnapshot && (nextSnap == null || nextSnap.Kind == SnapKind.Unrestorable || nextSnap.Kind == SnapKind.SensitiveClearOnly)) {
                failReason = "unrestorable_snapshot";
                return false;
            }
            myToken = ++st.NextToken;
            if (myToken == 0UL) myToken = ++st.NextToken;
            if (!store.EmptyWhenOpen()) {
                failReason = "clipboard_failed";
                return false;
            }
            clearedClip = true;
            if (stopTimerFn != null) stopTimerFn();
            if (store.SetFormatBytesWhenOpen(CF_UNICODETEXT, transientBytes)) {
                WriteExcludeMarkersWhenOpen(store);
                if (store.FormatAviTransient != 0u) store.SetFormatBytesWhenOpen(store.FormatAviTransient, BitConverter.GetBytes(myToken));
                wroteOk = true;
            } else {
                RestoreSnapDataWhenOpen(store, nextSnap);
                if (nextSnap != null && nextSnap.IsPlainFallback && nextSavedFallbackId != 0u) {
                    recoveredPlainFallbackId = nextSavedFallbackId;
                }
                failReason = "clipboard_set_failed";
            }
        } finally {
            store.Close();
        }
        if (!wroteOk) {
            if (clearedClip) {
                CancelClipRestoreCore(st, stopTimerFn);
                st.CurrentFallbackId = 0u;
                st.CurrentFallbackSeq = 0u;
                if (recoveredPlainFallbackId != 0u) {
                    uint recSeq = store.SequenceNumber;
                    if (recSeq != 0u && store.IsOwnedBySelf() && store.SequenceNumber == recSeq) {
                        st.CurrentFallbackId = recoveredPlainFallbackId;
                        st.CurrentFallbackSeq = recSeq;
                    }
                }
            }
            return false;
        }
        st.CurrentFallbackId = 0u;
        st.CurrentFallbackSeq = 0u;
        st.ExpectedToken = myToken;
        st.ExpectedSeq = store.SequenceNumber;
        st.RetryCount = 0;
        if (nextSnap != null && nextSnap.Kind != SnapKind.Unrestorable) {
            st.SavedClip = nextSnap;
            st.SavedFallbackId = nextSavedFallbackId;
            st.RestorePending = true;
        } else {
            st.SavedClip = null;
            st.SavedFallbackId = 0u;
            st.RestorePending = false;
        }
        return true;
    }

    private static bool WriteClipTextCore(ClipGuardState st, IClipStore store, string text, bool transientForPaste, Action stopTimerFn, Func<bool> isDeadlineExceededFn = null) {
        uint ignoredSeq;
        string ignoredReason;
        return WriteClipTextCore(st, store, text, transientForPaste, stopTimerFn, isDeadlineExceededFn, false, 0u, false, out ignoredSeq, out ignoredReason);
    }

    private static void FlushClipRestoreCore(ClipGuardState st, IClipStore store, Action retryTimerFn, Action stopTimerFn) {
        if (!st.RestorePending) return;
        ClipSnap snap = st.SavedClip;
        uint expSeq = st.ExpectedSeq;
        ulong expTok = st.ExpectedToken;
        uint savedFbId = st.SavedFallbackId;
        if (snap == null || snap.Kind == SnapKind.Unrestorable || store.SequenceNumber != expSeq) {
            CancelClipRestoreCore(st, stopTimerFn);
            return;
        }
        bool opened = false;
        int syncTries = (retryTimerFn != null) ? 1 : 3;
        for (int a = 0; a < syncTries; a++) {
            if (store.Open()) { opened = true; break; }
        }
        if (!opened) {
            if (retryTimerFn != null && st.RetryCount < MaxClipRestoreRetries) {
                st.RetryCount++;
                retryTimerFn();
                return;
            }
            CancelClipRestoreCore(st, stopTimerFn);
            return;
        }
        bool restoredPlainFallback = false;
        try {
            CancelClipRestoreCore(st, stopTimerFn);
            if (store.SequenceNumber != expSeq || !HasMatchingTransientTokenWhenOpen(store, expTok)) return;
            if (!store.EmptyWhenOpen()) return;
            RestoreSnapDataWhenOpen(store, snap);
            if (snap.IsPlainFallback && savedFbId != 0u) {
                restoredPlainFallback = true;
            }
        } finally {
            store.Close();
        }
        if (restoredPlainFallback && savedFbId != 0u) {
            uint restoredSeqAfter = store.SequenceNumber;
            if (restoredSeqAfter != 0u && store.IsOwnedBySelf() && store.SequenceNumber == restoredSeqAfter) {
                st.CurrentFallbackId = savedFbId;
                st.CurrentFallbackSeq = restoredSeqAfter;
            }
        }
    }

    private static void StopMainClipTimer() {
        if (_clipRestoreTimer != null) { try { _clipRestoreTimer.Stop(); } catch { } }
    }

    private static void StartMainClipTimerMs(int delayMs) {
        if (_clipRestoreTimer == null) {
            _clipRestoreTimer = new System.Windows.Forms.Timer();
            _clipRestoreTimer.Tick += (s, e) => {
                StopMainClipTimer();
                FlushClipRestoreCore(_clipState, _win32ClipStore, ArmRetryClipTimer, StopMainClipTimer);
            };
        }
        _clipRestoreTimer.Stop();
        _clipRestoreTimer.Interval = Math.Max(10, delayMs);
        _clipRestoreTimer.Start();
    }

    private static void ArmMainClipTimer() { StartMainClipTimerMs(ClipRestoreDelayMs); }
    private static void ArmRetryClipTimer() { StartMainClipTimerMs(ClipRestoreRetryDelayMs); }
    public static void RecordPhysicalPasteShortcut() { RecordPhysicalPasteShortcutCore(_clipState, _win32ClipStore); }
    public static uint GetActiveFallbackId() { return GetActiveFallbackIdCore(_clipState, _win32ClipStore); }
    public static uint[] GetConsumedFallbackIdsSnapshot() { return GetConsumedFallbackIdsSnapshotCore(_clipState); }
    public static bool IsClipRestorePending() { return _clipState.RestorePending; }
    public static bool PromotePendingRestoreToClearOnly(uint targetFallbackId) { return PromotePendingRestoreToClearOnlyCore(_clipState, targetFallbackId); }
    public static void ArmPendingClipRestore() { ArmPendingClipRestoreCore(_clipState, ArmMainClipTimer); }
    public static bool IsCurrentTransientClipOwned() { return IsCurrentTransientClipOwnedCore(_clipState, _win32ClipStore); }
    public static void CancelPendingClipRestore() { CancelClipRestoreCore(_clipState, StopMainClipTimer); }
    public static void FlushPendingClipRestore() { FlushClipRestoreCore(_clipState, _win32ClipStore, null, StopMainClipTimer); }

    public static bool WriteClipTextOnce(string text, bool transientForPaste, long startTick, int deadlineMs, bool requireOwnedTransient, uint clearAfterPasteIfFallbackId, bool requireRestorableSnapshot, out uint verifiedPersistentSeq, out string failReason) {
        Func<bool> expiredFn = (deadlineMs > 0) ? (Func<bool>)(() => IsDeadlineExceeded(startTick, deadlineMs)) : null;
        return WriteClipTextCore(_clipState, _win32ClipStore, text, transientForPaste, StopMainClipTimer, expiredFn, requireOwnedTransient, clearAfterPasteIfFallbackId, requireRestorableSnapshot, out verifiedPersistentSeq, out failReason);
    }
}
