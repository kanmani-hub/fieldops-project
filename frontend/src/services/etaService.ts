import api from "./api";

export interface ETAResponse {
  eta: string;
  duration_minutes: number;
  distance_meters: number;
  origin: { lat: number; lng: number };
  destination: { lat: number; lng: number };

  status?: 'calculated' | 'estimated' | 'unknown';
  traffic_delay_minutes?: number | null;
  fallback?: boolean;
}

export interface TechnicianRouteStatus {
  state: string;
  precision: string;
  degraded: boolean;
  fallback_used: boolean;
  fallback_reason?: string | null;
  eta_source?: string | null;
  distance_km?: number | null;
  duration_minutes?: number | null;
  traffic_delay_minutes?: number | null;
  cached?: boolean;
}

export interface TechnicianRouteDisplayResponse {
  status: 'AVAILABLE';
  ui_data: string[];
  technician_id: string;
  job_id: number | null;
  current_location: {
    latitude: number;
    longitude: number;
    last_ping?: string | null;
    stale?: boolean;
  } | null;
  job_site: {
    job_id: number;
    latitude: number | null;
    longitude: number | null;
    address?: string | null;
    job_status?: string | null;
  } | null;
  eta: {
    timestamp?: string | null;
    duration_minutes?: number | null;
    duration_unit?: string;
    traffic_delay_minutes?: number | null;
    distance_km?: number | null;
    traffic_model?: string | null;
  } | null;
  route_status: TechnicianRouteStatus;
  tenant_id: string;
  entity_id?: string | null;
  correlation_id?: string | null;
}

/**
 * Calculates live ETA for a single technician to a job site based on live GPS tracking.
 */
export const getTechnicianETA = async (
  technicianId: string,
  jobId: number
): Promise<ETAResponse | null> => {
  try {
    const response = await api.get('/api/v1/eta', {
      params: {
        technician_id: technicianId,
        job_id: jobId,
      },
    });
    return response.data;
  } catch (error) {
    console.error("Failed to fetch technician ETA:", error);
    return null;
  }
};

/**
 * Fetch authorized route display payload (current_location, job_site, eta, route_status)
 * with explicit degraded/fallback visibility instead of fake precision.
 */
export const getTechnicianRouteDisplay = async (
  technicianId: string,
  jobId?: number,
  tenantId?: string,
): Promise<TechnicianRouteDisplayResponse | null> => {
  try {
    const response = await api.get<TechnicianRouteDisplayResponse>(
      `/api/v1/tracking/route-display/${encodeURIComponent(technicianId)}`,
      {
        params: jobId !== undefined ? { job_id: jobId } : undefined,
        headers: tenantId ? { 'X-Tenant-ID': tenantId } : undefined,
      },
    );
    return response.data;
  } catch (error) {
    console.error("Failed to fetch technician route display:", error);
    return null;
  }
};
