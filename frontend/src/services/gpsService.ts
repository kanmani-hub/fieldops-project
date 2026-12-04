import api from './api';

export interface GPSPingPayload {
  technician_id: string;
  job_id: string;
  latitude: number;
  longitude: number;
  timestamp: string;
  accuracy?: number | null;
  altitude?: number | null;
}

/** Send the current device position for one authorized active technician job. */
export const sendGPSPing = (
  tenantId: string,
  payload: GPSPingPayload,
  options?: { liveTracking?: boolean },
) =>
  api.post('/api/v1/gps/ping', payload, {
    params: options?.liveTracking ? { live_tracking: true } : undefined,
    headers: { 'X-Tenant-ID': tenantId },
  });

export interface GPSHistoryPoint {
  id: string;
  technician_id: string;
  job_id: string;
  latitude: number;
  longitude: number;
  timestamp: string;
  accuracy: number | null;
  altitude: number | null;
  tenant_id: string;
  created_at: string;
}

export const getGPSHistory = async (
  technicianId: string,
  params?: { job_id?: string; start_time?: string; end_time?: string }
): Promise<GPSHistoryPoint[]> => {
  const response = await api.get<GPSHistoryPoint[]>(`/api/v1/gps/history/${technicianId}`, { params });
  return response.data;
};


export interface TechnicianAvailabilityLocationPayload {
  latitude: number;
  longitude: number;
  accuracy?: number | null;
  altitude?: number | null;
  timestamp: string;
}

/**
 * Send the technician's current location while they are available,
 * before a job has been assigned.
 */
export const sendTechnicianAvailabilityLocation = (
  tenantId: string,
  payload: TechnicianAvailabilityLocationPayload,
) =>
  api.post(
    '/api/v1/gps/availability',
    payload,
    {
      headers: {
        'X-Tenant-ID': tenantId,
      },
    },
  );

export interface TechnicianLocationUpdatePayload {
  event: string;
  tenant_id: string;
  technician_id: string;
  latitude: number;
  longitude: number;
  job_id?: string;
  accuracy?: number | null;
  altitude?: number | null;
  speed?: number | null;
  heading?: number | null;
  timestamp?: string;
}

/**
 * Helper to subscribe to real-time technician location updates on a Socket.IO connection.
 */
export const subscribeTechnicianLocationUpdates = (
  socket: any,
  callback: (event: TechnicianLocationUpdatePayload) => void
): (() => void) => {
  if (!socket) return () => {};
  const handler = (payload: TechnicianLocationUpdatePayload) => {
    callback(payload);
  };
  socket.on("technician.location.updated", handler);
  socket.on("technician_location_updated", handler);
  return () => {
    socket.off("technician.location.updated", handler);
    socket.off("technician_location_updated", handler);
  };
};

export interface TechnicianRouteUpdatePayload {
  type?: string;
  event: string;
  status: 'AVAILABLE';
  ui_data: string[];
  tenant_id: string;
  technician_id: string;
  job_id?: number | string | null;
  correlation_id?: string | null;
  current_location: { latitude: number; longitude: number; last_ping?: string | null; stale?: boolean } | null;
  job_site: { job_id?: number | string; latitude?: number | null; longitude?: number | null; address?: string | null } | null;
  eta: { timestamp?: string | null; duration_minutes?: number | null; traffic_delay_minutes?: number | null; distance_km?: number | null } | null;
  route_status: {
    state: string;
    precision: string;
    degraded: boolean;
    fallback_used: boolean;
    fallback_reason?: string | null;
  };
}

/**
 * Subscribe to real-time authorized technician route display updates on a Socket.IO connection.
 */
export const subscribeTechnicianRouteUpdates = (
  socket: any,
  callback: (event: TechnicianRouteUpdatePayload) => void
): (() => void) => {
  if (!socket) return () => {};
  const handler = (payload: TechnicianRouteUpdatePayload) => {
    callback(payload);
  };
  socket.on("technician.route.updated", handler);
  socket.on("route_display_update", handler);
  return () => {
    socket.off("technician.route.updated", handler);
    socket.off("route_display_update", handler);
  };
};
