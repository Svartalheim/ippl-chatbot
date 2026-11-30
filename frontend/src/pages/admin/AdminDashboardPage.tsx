import React, { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import {
  Activity,
  AlertTriangle,
  ArrowUpRight,
  CheckCircle2,
  Clock,
  Database,
  Download,
  Layers,
  Lock,
  MessageSquare,
  RefreshCw,
  Server,
  ShieldAlert,
  Sparkles,
  ThumbsUp,
  UserCheck,
  Users,
} from "lucide-react";
import { api, downloadFile } from "../../api/client";
import { useAuth } from "../../context/AuthContext";

interface ServiceStatus {
  name: string;
  status: "Sehat" | "Sibuk" | "Gangguan" | string;
  detail: string;
}

interface DashboardData {
  queries_today: number;
  queries_yesterday: number;
  p95_latency_seconds: number | null;
  p95_target_seconds: number;
  active_users_count: number;
  registered_accounts_count: number;
  active_sessions_count: number | null;
  positive_feedback_ratio: number | null;
  positive_feedbacks_count: number;
  total_feedbacks_count: number;
  hourly_p95_latency: Array<{
    hour: string;
    latency_seconds: number | null;
    queries_count: number;
  }>;
  services_status: Record<string, ServiceStatus>;
  unhealthy_services: string[];
  documents_by_classification: {
    Public: number;
    HR: number;
    Finance: number;
    Legal?: number;
    Confidential: number;
    total: number;
  };
  security_events_24h: {
    security_alerts?: number;
    prompt_injection_blocked: number;
    rbac_denied: number;
    keycloak_login_failed: number;
  };
}

// Urutan & ikon baris status layanan
const SERVICE_ROWS: Array<{ key: string; icon: React.ElementType }> = [
  { key: "fastapi", icon: Server },
  { key: "postgres", icon: Database },
  { key: "llm", icon: Sparkles },
  { key: "embedding", icon: Layers },
  { key: "keycloak", icon: UserCheck },
  { key: "worker", icon: Activity },
];

const statusBadge = (status: string) => {
  if (status === "Sehat") return "bg-emerald-50 text-emerald-700 border-emerald-200";
  if (status === "Sibuk") return "bg-amber-50 text-amber-700 border-amber-200";
  return "bg-red-50 text-red-700 border-red-200";
};

const formatSeconds = (s: number) => s.toFixed(1).replace(".", ",");

/** Perbandingan kueri hari ini vs kemarin, tanpa angka karangan. */
const queryTrend = (today: number, yesterday: number): { text: string; className: string } => {
  if (yesterday === 0) {
    return {
      text: today === 0 ? "Belum ada kueri kemarin & hari ini" : "Kemarin: 0 kueri",
      className: "text-gray-500",
    };
  }
  const pct = Math.round(((today - yesterday) / yesterday) * 100);
  const sign = pct > 0 ? "+" : "";
  return {
    text: `${sign}${pct}% dari kemarin (${yesterday.toLocaleString("id-ID")})`,
    className: pct >= 0 ? "text-emerald-600" : "text-gray-500",
  };
};

export const AdminDashboardPage: React.FC = () => {
  const { canViewAudit } = useAuth();
  const [data, setData] = useState<DashboardData | null>(null);
  const [isLoading, setIsLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const loadDashboard = async () => {
    setIsLoading(true);
    setError(null);
    try {
      const res = await api.get<DashboardData>("/admin/dashboard/health");
      setData(res);
    } catch (err: any) {
      console.error("Gagal memuat dasbor kesehatan:", err);
      setError(err?.message || "Gagal memuat dasbor kesehatan");
    } finally {
      setIsLoading(false);
    }
  };

  useEffect(() => {
    loadDashboard();
  }, []);

  if (isLoading && !data) {
    return (
      <div className="flex-1 flex flex-col items-center justify-center p-12 text-gray-500">
        <RefreshCw className="w-8 h-8 animate-spin text-red-600 mb-3" />
        <span className="text-sm font-medium">Memuat dasbor kesehatan sistem...</span>
      </div>
    );
  }

  if (!data) {
    return (
      <div className="flex-1 flex flex-col items-center justify-center p-12 text-center gap-3">
        <AlertTriangle className="w-8 h-8 text-red-600" />
        <p className="text-sm font-semibold text-gray-800">Dasbor tidak dapat dimuat</p>
        <p className="text-xs text-gray-500 max-w-md">{error}</p>
        <button
          onClick={loadDashboard}
          className="px-3 py-1.5 text-xs font-semibold text-white bg-red-600 hover:bg-red-700 rounded-lg"
        >
          Coba lagi
        </button>
      </div>
    );
  }

  const target = data.p95_target_seconds;
  const p95 = data.p95_latency_seconds;
  const trend = queryTrend(data.queries_today, data.queries_yesterday);
  const unhealthy = data.unhealthy_services;

  const hourly = data.hourly_p95_latency;
  const maxHourlyLatency = Math.max(
    target,
    ...hourly.map((h) => h.latency_seconds ?? 0)
  );
  const hasHourlyData = hourly.some((h) => h.queries_count > 0);
  // Label sumbu waktu diambil dari slot sebenarnya (bukan teks tetap)
  const axisLabels = hourly.length
    ? [0, 6, 12, 18].filter((i) => i < hourly.length).map((i) => hourly[i].hour).concat("Sekarang")
    : [];

  return (
    <div className="p-8 space-y-6 max-w-7xl mx-auto w-full">
      {/* Header Halaman */}
      <div className="flex flex-col md:flex-row md:items-center md:justify-between gap-4">
        <div>
          <h1 className="text-2xl font-bold text-gray-900 tracking-tight">
            Dasbor Kesehatan Sistem
          </h1>
          <p className="text-xs text-gray-500 mt-1">
            Pantau layanan, kinerja kueri, dan umpan balik pengguna.
          </p>
        </div>

        <div className="flex items-center gap-3">
          {unhealthy.length === 0 ? (
            <div className="flex items-center gap-2 px-3 py-1.5 bg-emerald-50 text-emerald-700 border border-emerald-200 rounded-full text-xs font-semibold shadow-sm">
              <span className="w-2 h-2 rounded-full bg-emerald-500 animate-pulse"></span>
              <span>Semua layanan berjalan</span>
            </div>
          ) : (
            <div
              title={unhealthy.join(", ")}
              className="flex items-center gap-2 px-3 py-1.5 bg-red-50 text-red-700 border border-red-200 rounded-full text-xs font-semibold shadow-sm"
            >
              <span className="w-2 h-2 rounded-full bg-red-500 animate-pulse"></span>
              <span>{unhealthy.length} layanan bermasalah</span>
            </div>
          )}

          <button
            type="button"
            onClick={loadDashboard}
            disabled={isLoading}
            title="Muat ulang"
            className="p-1.5 bg-white border border-gray-200 hover:bg-gray-50 text-gray-600 rounded-xl shadow-sm transition disabled:opacity-50"
          >
            <RefreshCw className={`w-3.5 h-3.5 ${isLoading ? "animate-spin" : ""}`} />
          </button>

          {canViewAudit && (
          <button
            type="button"
            onClick={() => downloadFile("/audit/export-csv", "audit_log.csv").catch((e) => alert(e.message))}
            className="flex items-center gap-1.5 px-3 py-1.5 bg-white border border-gray-200 hover:bg-gray-50 text-gray-700 text-xs font-medium rounded-xl shadow-sm transition"
          >
            <Download className="w-3.5 h-3.5" />
            <span>Unduh log audit</span>
          </button>
          )}
        </div>
      </div>

      {/* 4 Kartu KPI Utama */}
      <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4">
        {/* KPI 1: Kueri hari ini */}
        <div className="bg-white p-5 rounded-2xl border border-gray-200/80 shadow-sm">
          <div className="flex items-center justify-between text-gray-500 text-xs mb-2">
            <span className="font-medium">Kueri hari ini</span>
            <MessageSquare className="w-4 h-4 text-red-500" />
          </div>
          <div className="text-2xl font-extrabold text-gray-900">
            {data.queries_today.toLocaleString("id-ID")}
          </div>
          <p className={`text-[11px] font-medium mt-1 ${trend.className}`}>{trend.text}</p>
        </div>

        {/* KPI 2: p95 */}
        <div className="bg-white p-5 rounded-2xl border border-gray-200/80 shadow-sm">
          <div className="flex items-center justify-between text-gray-500 text-xs mb-2">
            <span className="font-medium">Waktu respons p95 · 24 jam</span>
            <Clock className="w-4 h-4 text-blue-500" />
          </div>
          <div className="text-2xl font-extrabold text-gray-900">
            {p95 === null ? "—" : `${formatSeconds(p95)} dtk`}
          </div>
          {p95 === null ? (
            <p className="text-[11px] text-gray-500 font-medium mt-1">Belum ada kueri 24 jam terakhir</p>
          ) : p95 < target ? (
            <p className="text-[11px] text-emerald-600 font-medium mt-1 flex items-center gap-1">
              <CheckCircle2 className="w-3 h-3" />
              <span>Target &lt; {formatSeconds(target)} dtk tercapai</span>
            </p>
          ) : (
            <p className="text-[11px] text-amber-600 font-medium mt-1 flex items-center gap-1">
              <AlertTriangle className="w-3 h-3" />
              <span>Melebihi target {formatSeconds(target)} dtk</span>
            </p>
          )}
        </div>

        {/* KPI 3: Pengguna aktif */}
        <div className="bg-white p-5 rounded-2xl border border-gray-200/80 shadow-sm">
          <div className="flex items-center justify-between text-gray-500 text-xs mb-2">
            <span className="font-medium">Pengguna aktif · 24 jam</span>
            <Users className="w-4 h-4 text-purple-500" />
          </div>
          <div className="text-2xl font-extrabold text-gray-900">
            {data.active_users_count}
          </div>
          <p className="text-[11px] text-gray-500 font-medium mt-1">
            dari {data.registered_accounts_count} akun terdaftar
            {data.active_sessions_count !== null && ` · ${data.active_sessions_count} sesi login`}
          </p>
        </div>

        {/* KPI 4: Umpan balik positif */}
        <div className="bg-white p-5 rounded-2xl border border-gray-200/80 shadow-sm">
          <div className="flex items-center justify-between text-gray-500 text-xs mb-2">
            <span className="font-medium">Umpan balik positif</span>
            <ThumbsUp className="w-4 h-4 text-emerald-500" />
          </div>
          <div className="text-2xl font-extrabold text-gray-900">
            {data.positive_feedback_ratio === null ? "—" : `${Math.round(data.positive_feedback_ratio)}%`}
          </div>
          <p className="text-[11px] text-gray-500 font-medium mt-1">
            {data.total_feedbacks_count === 0
              ? "Belum ada penilaian"
              : `${data.positive_feedbacks_count} dari ${data.total_feedbacks_count} penilaian`}
          </p>
        </div>
      </div>

      {/* Baris Tengah: Grafik Latensi & Status Layanan */}
      <div className="grid grid-cols-1 lg:grid-cols-3 gap-6">
        {/* Grafik Batang Latensi p95 (2/3 lebar) */}
        <div className="lg:col-span-2 bg-white p-6 rounded-2xl border border-gray-200/80 shadow-sm flex flex-col justify-between">
          <div>
            <div className="flex items-center justify-between mb-4">
              <div>
                <h3 className="text-sm font-bold text-gray-900">Latensi kueri p95</h3>
                <span className="text-xs text-gray-400">24 jam terakhir · per jam</span>
              </div>

              <div className="flex items-center gap-4 text-xs">
                <span className="flex items-center gap-1.5 text-red-600 font-medium">
                  <span className="w-2.5 h-2.5 rounded-full bg-red-500"></span>
                  p95 (dtk)
                </span>
                <span className="flex items-center gap-1.5 text-gray-400 font-medium">
                  <span className="w-4 h-0.5 bg-gray-300"></span>
                  Target {formatSeconds(target)} dtk
                </span>
              </div>
            </div>

            {/* Visualisasi Bar Chart */}
            <div className="relative h-44 flex items-end gap-1.5 pt-6 pb-2 border-b border-gray-100">
              {/* Garis target */}
              <div
                className="absolute left-0 right-0 border-t border-dashed border-gray-300 pointer-events-none"
                style={{ bottom: `calc(${(target / maxHourlyLatency) * 100}% * 0.85 + 0.5rem)` }}
              />
              {!hasHourlyData && (
                <div className="absolute inset-0 flex items-center justify-center text-xs text-gray-400">
                  Belum ada kueri dalam 24 jam terakhir
                </div>
              )}
              {hourly.map((slot, i) => {
                const empty = slot.latency_seconds === null;
                const heightPercent = empty
                  ? 0
                  : Math.max(2, Math.min(100, Math.round(((slot.latency_seconds as number) / maxHourlyLatency) * 100)));
                return (
                  <div
                    key={i}
                    className="flex-1 flex flex-col items-center justify-end h-full group relative"
                  >
                    <div className="absolute -top-10 opacity-0 group-hover:opacity-100 bg-gray-900 text-white text-[10px] px-2 py-1 rounded shadow pointer-events-none transition z-10 whitespace-nowrap">
                      {empty
                        ? `${slot.hour}: tidak ada kueri`
                        : `${slot.hour}: ${formatSeconds(slot.latency_seconds as number)} dtk (${slot.queries_count} kueri)`}
                    </div>
                    {empty ? (
                      <div className="w-full h-0.5 rounded bg-gray-100" />
                    ) : (
                      <div
                        style={{ height: `${heightPercent}%` }}
                        className={`w-full rounded-t transition-all ${
                          (slot.latency_seconds as number) >= target
                            ? "bg-amber-400 group-hover:bg-amber-500"
                            : "bg-red-400/80 group-hover:bg-red-600"
                        }`}
                      ></div>
                    )}
                  </div>
                );
              })}
            </div>

            {/* Label Waktu Horisontal (dari data) */}
            <div className="flex justify-between text-[10px] text-gray-400 pt-2 font-mono">
              {axisLabels.map((label, i) => (
                <span key={i}>{label}</span>
              ))}
            </div>
          </div>
        </div>

        {/* Status Layanan (1/3 lebar) */}
        <div className="bg-white p-6 rounded-2xl border border-gray-200/80 shadow-sm flex flex-col">
          <h3 className="text-sm font-bold text-gray-900 mb-4">Status layanan</h3>

          <div className="space-y-3">
            {SERVICE_ROWS.filter(({ key }) => data.services_status[key]).map(({ key, icon: Icon }, idx, arr) => {
              const svc = data.services_status[key];
              return (
                <div
                  key={key}
                  className={`flex items-center justify-between gap-3 ${
                    idx < arr.length - 1 ? "pb-3 border-b border-gray-100" : ""
                  }`}
                >
                  <div className="flex items-center gap-2.5 min-w-0">
                    <Icon className="w-4 h-4 text-gray-400 shrink-0" />
                    <div className="min-w-0">
                      <span className="text-xs font-bold text-gray-800 block truncate" title={svc.name}>
                        {svc.name}
                      </span>
                      <span className="text-[11px] text-gray-400 block truncate" title={svc.detail}>
                        {svc.detail}
                      </span>
                    </div>
                  </div>
                  <span
                    className={`px-2 py-0.5 rounded-full text-[10px] font-bold border shrink-0 ${statusBadge(svc.status)}`}
                  >
                    ● {svc.status}
                  </span>
                </div>
              );
            })}
          </div>
        </div>
      </div>

      {/* Baris Bawah: Dokumen per Klasifikasi & Kejadian Keamanan */}
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-6">
        {/* Dokumen per Klasifikasi */}
        <div className="bg-white p-6 rounded-2xl border border-gray-200/80 shadow-sm">
          <div className="flex items-center justify-between mb-4">
            <h3 className="text-sm font-bold text-gray-900">Dokumen per klasifikasi</h3>
            <span className="text-xs text-gray-400">
              Total {data.documents_by_classification.total} dokumen
            </span>
          </div>

          <div className="space-y-3.5">
            {[
              { label: "Public", count: data.documents_by_classification.Public, barColor: "bg-emerald-500" },
              { label: "HR", count: data.documents_by_classification.HR, barColor: "bg-blue-600" },
              { label: "Finance", count: data.documents_by_classification.Finance, barColor: "bg-amber-500" },
              { label: "Legal", count: data.documents_by_classification.Legal ?? 0, barColor: "bg-teal-600" },
              { label: "Confidential", count: data.documents_by_classification.Confidential, barColor: "bg-red-600" },
            ].map((item) => {
              const maxDocs = Math.max(1, data.documents_by_classification.total);
              const percent = Math.round((item.count / maxDocs) * 100);
              return (
                <div key={item.label} className="space-y-1">
                  <div className="flex justify-between text-xs font-medium">
                    <span className="text-gray-700">{item.label}</span>
                    <span className="text-gray-900 font-bold">{item.count}</span>
                  </div>
                  <div className="w-full h-2.5 bg-gray-100 rounded-full overflow-hidden">
                    <div
                      style={{ width: `${item.count === 0 ? 0 : Math.max(4, percent)}%` }}
                      className={`h-full rounded-full ${item.barColor} transition-all duration-500`}
                    ></div>
                  </div>
                </div>
              );
            })}
          </div>
        </div>

        {/* Kejadian Keamanan · 24 Jam */}
        <div className="bg-white p-6 rounded-2xl border border-gray-200/80 shadow-sm flex flex-col justify-between">
          <div>
            <h3 className="text-sm font-bold text-gray-900 mb-4">Kejadian keamanan · 24 jam</h3>

            <div className="space-y-4">
              {(data.security_events_24h.security_alerts ?? 0) > 0 && (
                <div className="flex items-center gap-3 p-3 rounded-xl bg-red-600 text-white">
                  <ShieldAlert className="w-5 h-5 shrink-0" />
                  <div>
                    <span className="text-xs font-bold block">
                      {data.security_events_24h.security_alerts} peringatan keamanan aktif
                    </span>
                    <span className="text-[11px] text-red-100">
                      Aktor dengan kejadian berisiko berulang. Tinjau log audit (SECURITY_ALERT) dan akhiri sesinya bila perlu.
                    </span>
                  </div>
                </div>
              )}
              <div className="flex items-center gap-3 p-3 rounded-xl bg-red-50/70 border border-red-100">
                <AlertTriangle className="w-5 h-5 text-red-600 shrink-0" />
                <div>
                  <span className="text-xs font-bold text-gray-900 block">
                    {data.security_events_24h.prompt_injection_blocked} percobaan prompt injection diblokir
                  </span>
                  <span className="text-[11px] text-gray-500">
                    Sistem otomatis menghentikan kueri sebelum LLM
                  </span>
                </div>
              </div>

              <div className="flex items-center gap-3 p-3 rounded-xl bg-amber-50/70 border border-amber-100">
                <Lock className="w-5 h-5 text-amber-600 shrink-0" />
                <div>
                  <span className="text-xs font-bold text-gray-900 block">
                    {data.security_events_24h.rbac_denied} kueri ditolak filter RBAC
                  </span>
                  <span className="text-[11px] text-gray-500">
                    Dokumen terkait di luar klasifikasi izin peran pengguna
                  </span>
                </div>
              </div>

              <div className="flex items-center gap-3 p-3 rounded-xl bg-gray-50 border border-gray-200">
                <ShieldAlert className="w-5 h-5 text-gray-600 shrink-0" />
                <div>
                  <span className="text-xs font-bold text-gray-900 block">
                    {data.security_events_24h.keycloak_login_failed} login gagal di Keycloak
                  </span>
                  <span className="text-[11px] text-gray-500">
                    Upaya login dengan kredensial salah atau token expired
                  </span>
                </div>
              </div>
            </div>
          </div>

          {canViewAudit && (
          <div className="pt-4 border-t border-gray-100 mt-4">
            <Link
              to="/auditor"
              className="inline-flex items-center gap-1.5 text-xs font-bold text-red-600 hover:text-red-700 transition"
            >
              <span>Lihat detail di log audit</span>
              <ArrowUpRight className="w-3.5 h-3.5" />
            </Link>
          </div>
          )}
        </div>
      </div>
    </div>
  );
};
