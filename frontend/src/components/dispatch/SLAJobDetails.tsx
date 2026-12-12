import { useEffect, useState } from "react";
import { Clock3, AlertTriangle, CheckCircle2, CircleHelp } from "lucide-react";
import { getJobSla } from "../../services/planningService";

interface SLAState {
  job_id?: string | number;
  deadline?: string | null;
  remaining_minutes?: number;
  status?: string;
  is_critical?: boolean;
  is_breached?: boolean;
}

interface SLAJobDetailsProps {
  jobId: number;
  jobDeadline?: string | null;
}

const milestoneNames = ["Response", "Assignment", "Arrival", "Resolution"];

export default function SLAJobDetails({ jobId, jobDeadline }: SLAJobDetailsProps) {
  const [sla, setSla] = useState<SLAState | null>(null);
  const [loading, setLoading] = useState(true);
  const [unavailable, setUnavailable] = useState(false);
  const [nowMs, setNowMs] = useState(() => Date.now());

  useEffect(() => {
    const intervalId = window.setInterval(() => setNowMs(Date.now()), 30_000);
    return () => window.clearInterval(intervalId);
  }, []);

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    setUnavailable(false);
    getJobSla(jobId)
      .then((response) => {
        if (cancelled) return;
        const data = response?.data ?? response;
        setSla(data && typeof data === "object" ? data : null);
      })
      .catch(() => {
        if (!cancelled) {
          setSla(null);
          setUnavailable(true);
        }
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => { cancelled = true; };
  }, [jobId]);

  const deadlineMs = sla?.deadline ? new Date(sla.deadline).getTime() : Number.NaN;
  const remainingMs = Number.isFinite(deadlineMs) ? deadlineMs - nowMs : null;
  const isBreached = sla?.is_breached || (remainingMs !== null && remainingMs <= 0);
  const isCritical = sla?.is_critical || (remainingMs !== null && remainingMs <= 15 * 60 * 1000 && remainingMs > 0);
  const remainingMinutes = remainingMs === null ? sla?.remaining_minutes : Math.max(0, Math.ceil(remainingMs / 60_000));

  const tone = isBreached
    ? { color: "#B91C1C", background: "#FEF2F2", border: "#FECACA", label: "Breached", Icon: AlertTriangle }
    : isCritical
      ? { color: "#A16207", background: "#FFFBEB", border: "#FDE68A", label: "At risk", Icon: AlertTriangle }
      : sla
        ? { color: "#087B50", background: "#ECFDF3", border: "#BBF7D0", label: sla.status?.toLowerCase() === "paused" ? "Paused" : "On track", Icon: CheckCircle2 }
        : { color: "#64748B", background: "#F8FAFC", border: "#E2E8F0", label: "Unavailable", Icon: CircleHelp };
  const StatusIcon = tone.Icon;

  return (
    <section
      aria-label={`SLA details for job ${jobId}`}
      style={{ padding: "16px 18px", background: "#F8FBF9", borderTop: "1px solid #E3ECE7" }}
    >
      <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 12, flexWrap: "wrap", marginBottom: 12 }}>
        <div>
          <div style={{ fontSize: 14, fontWeight: 700, color: "#24382C" }}>SLA overview · Job #{jobId}</div>
          <div style={{ marginTop: 3, fontSize: 12, color: "#728176" }}>Job progress and SLA health are tracked separately.</div>
        </div>
        <span style={{ display: "inline-flex", gap: 6, alignItems: "center", padding: "5px 10px", borderRadius: 999, color: tone.color, background: tone.background, border: `1px solid ${tone.border}`, fontWeight: 700, fontSize: 12 }}>
          <StatusIcon size={14} /> Overall SLA: {tone.label}
        </span>
      </div>

      {loading ? (
        <div role="status" style={{ color: "#64748B", fontSize: 12 }}>Loading the current SLA deadline…</div>
      ) : unavailable || !sla ? (
        <div style={{ padding: 12, borderRadius: 9, background: "#FFFFFF", border: "1px solid #E3ECE7", color: "#64748B", fontSize: 12 }}>
          {jobDeadline
            ? "A deadline is saved, but no active SLA timer is available for this job."
            : "No SLA deadline is saved for this job. New bookings and assignments use the provider’s priority policy; existing active jobs receive deadlines through the SLA backfill migration."}
        </div>
      ) : (
        <>
          <div style={{ display: "flex", alignItems: "center", gap: 8, padding: "10px 12px", borderRadius: 9, background: "#FFFFFF", border: "1px solid #E3ECE7", marginBottom: 12 }}>
            <Clock3 size={16} color="#16864E" />
            <span style={{ color: "#405749", fontSize: 12 }}>Current overall deadline</span>
            <strong style={{ marginLeft: "auto", color: "#24382C", fontSize: 12 }}>
              {sla.deadline ? new Date(sla.deadline).toLocaleString() : "Not provided"}
              {typeof remainingMinutes === "number" && !isBreached && (
                <span style={{ marginLeft: 8, color: tone.color }}>· {remainingMinutes} min remaining</span>
              )}
              {isBreached && <span style={{ marginLeft: 8, color: tone.color }}>· Deadline passed</span>}
            </strong>
          </div>
          <div style={{ fontSize: 11, fontWeight: 700, color: "#52655A", marginBottom: 7, textTransform: "uppercase", letterSpacing: ".04em" }}>Milestone tracking</div>
          <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(150px, 1fr))", gap: 8 }}>
            {milestoneNames.map((name) => (
              <div key={name} style={{ padding: "9px 10px", borderRadius: 8, background: "#FFFFFF", border: "1px solid #E3ECE7" }}>
                <div style={{ fontSize: 12, fontWeight: 650, color: "#33473B" }}>{name}</div>
                <div style={{ fontSize: 11, marginTop: 3, color: "#7A8980" }}>Milestone target not available yet</div>
              </div>
            ))}
          </div>
          <div style={{ marginTop: 9, fontSize: 11, color: "#728176" }}>
            The current backend provides one overall job deadline. Individual response, assignment, arrival, and resolution targets will appear here when those milestone records are available.
          </div>
        </>
      )}
    </section>
  );
}
