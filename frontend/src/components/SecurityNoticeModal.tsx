import React, { useEffect, useState } from "react";
import { AlertTriangle, KeyRound, Lock, ShieldAlert, ShieldCheck, X } from "lucide-react";
import { api } from "../api/client";
import { useAuth } from "../context/AuthContext";

/** Ditandai oleh AuthContext.login(); pemberitahuan hanya muncul sekali per login. */
export const SECURITY_NOTICE_FLAG = "security_notice_pending";

type RiskyAction = "PROMPT_INJECTION" | "QUERY_DENIED" | "LOGIN_FAILED";

interface SecurityEvent {
  id: number;
  action: RiskyAction;
  created_at: string;
  ip_address: string | null;
  title: string;
  reason: string;
  query: string | null;
  classification: string | null;
}

interface SecurityEventsResponse {
  window_hours: number;
  total: number;
  counts: Record<RiskyAction, number>;
  events: SecurityEvent[];
}

const ACTION_STYLE: Record<RiskyAction, { label: string; icon: React.ElementType; chip: string; iconBox: string }> = {
  PROMPT_INJECTION: {
    label: "Prompt injection",
    icon: ShieldAlert,
    chip: "bg-red-50 text-red-700 border-red-200",
    iconBox: "bg-red-50 text-red-600",
  },
  QUERY_DENIED: {
    label: "Ditolak RBAC",
    icon: Lock,
    chip: "bg-amber-50 text-amber-700 border-amber-200",
    iconBox: "bg-amber-50 text-amber-600",
  },
  LOGIN_FAILED: {
    label: "Login gagal",
    icon: KeyRound,
    chip: "bg-gray-100 text-gray-700 border-gray-200",
    iconBox: "bg-gray-100 text-gray-600",
  },
};

const formatTime = (iso: string) =>
  new Date(iso).toLocaleString("id-ID", {
    day: "numeric",
    month: "short",
    hour: "2-digit",
    minute: "2-digit",
  });

/**
 * Pemberitahuan keamanan setelah login: daftar pelanggaran akun ini dalam 24 jam terakhir
 * (PROMPT_INJECTION, QUERY_DENIED, LOGIN_FAILED) beserta alasan tiap kejadian.
 * Dipasang sekali di App; tidak menampilkan apa pun bila tidak ada kejadian.
 */
export const SecurityNoticeModal: React.FC = () => {
  const { isAuthenticated } = useAuth();
  const [data, setData] = useState<SecurityEventsResponse | null>(null);

  useEffect(() => {
    if (!isAuthenticated) return;
    let pending = false;
    try {
      pending = sessionStorage.getItem(SECURITY_NOTICE_FLAG) === "1";
      // Hapus penanda dulu agar muat ulang halaman tidak memunculkannya lagi
      sessionStorage.removeItem(SECURITY_NOTICE_FLAG);
    } catch {
      /* sessionStorage tidak tersedia */
    }
    if (!pending) return;

    api
      .get<SecurityEventsResponse>("/auth/security-events")
      .then((res) => {
        if (res.total > 0) setData(res);
      })
      .catch((err) => console.error("Gagal memuat kejadian keamanan:", err));
  }, [isAuthenticated]);

  useEffect(() => {
    if (!data) return;
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && setData(null);
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [data]);

  if (!data) return null;

  const close = () => setData(null);
  const summary = (Object.keys(ACTION_STYLE) as RiskyAction[]).filter((a) => data.counts[a] > 0);

  return (
    <div className="fixed inset-0 z-[60] flex items-center justify-center bg-black/70 backdrop-blur-sm p-4">
      <div
        role="alertdialog"
        aria-labelledby="security-notice-title"
        className="relative w-full max-w-lg max-h-[85vh] flex flex-col bg-white text-gray-900 rounded-2xl shadow-2xl border border-gray-200"
      >
        <button onClick={close} className="absolute top-4 right-4 text-gray-400 hover:text-gray-600 transition" title="Tutup">
          <X className="w-5 h-5" />
        </button>

        {/* Header */}
        <div className="p-6 pb-4">
          <div className="flex items-center gap-3 mb-3">
            <div className="w-10 h-10 rounded-xl bg-amber-50 text-amber-600 flex items-center justify-center">
              <AlertTriangle className="w-5 h-5" />
            </div>
            <h2 id="security-notice-title" className="text-xl font-bold text-gray-900">
              Pemberitahuan keamanan
            </h2>
          </div>
          <p className="text-sm text-gray-600 leading-relaxed">
            Dalam {data.window_hours} jam terakhir tercatat <strong>{data.total} kejadian</strong> pada akun Anda.
            Periksa rinciannya di bawah.
          </p>
          <div className="flex flex-wrap gap-2 mt-3">
            {summary.map((a) => (
              <span key={a} className={`px-2.5 py-1 rounded-full text-[11px] font-semibold border ${ACTION_STYLE[a].chip}`}>
                {data.counts[a]}× {ACTION_STYLE[a].label}
              </span>
            ))}
          </div>
        </div>

        {/* Daftar kejadian */}
        <div className="flex-1 min-h-0 overflow-y-auto px-6 space-y-3">
          {data.events.map((e) => {
            const style = ACTION_STYLE[e.action];
            const Icon = style.icon;
            return (
              <div key={e.id} className="flex gap-3 p-3 rounded-xl border border-gray-200 bg-gray-50/60">
                <div className={`w-8 h-8 rounded-lg flex items-center justify-center shrink-0 ${style.iconBox}`}>
                  <Icon className="w-4 h-4" />
                </div>
                <div className="min-w-0 flex-1">
                  <div className="flex items-baseline justify-between gap-2">
                    <span className="text-xs font-bold text-gray-900">{e.title}</span>
                    <span className="text-[10px] text-gray-400 shrink-0">{formatTime(e.created_at)}</span>
                  </div>
                  <p className="text-[11px] text-gray-600 leading-relaxed mt-0.5">{e.reason}</p>
                  {e.query && (
                    <p className="mt-1.5 text-[11px] font-mono text-gray-700 bg-white border border-gray-200 rounded-lg px-2 py-1 break-words">
                      "{e.query}"
                    </p>
                  )}
                  {e.action === "LOGIN_FAILED" && e.ip_address && (
                    <p className="mt-1 text-[10px] text-gray-400">Dari alamat IP {e.ip_address}</p>
                  )}
                </div>
              </div>
            );
          })}
        </div>

        {/* Footer */}
        <div className="p-6 pt-4">
          <div className="flex items-center gap-2 p-3 bg-gray-50 rounded-xl border border-gray-100 text-xs text-gray-500 mb-4">
            <ShieldCheck className="w-4 h-4 text-emerald-600 shrink-0" />
            <span>
              Semua kejadian ini tercatat di log audit imutabel. Jika ada yang tidak Anda kenali, segera hubungi Admin.
            </span>
          </div>
          <div className="flex justify-end">
            <button
              type="button"
              onClick={close}
              autoFocus
              className="px-5 py-2 text-sm font-semibold text-white bg-[#C92A2A] hover:bg-[#A61E1E] rounded-xl shadow-md transition"
            >
              Saya mengerti
            </button>
          </div>
        </div>
      </div>
    </div>
  );
};
