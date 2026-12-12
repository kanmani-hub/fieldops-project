import { useEffect, useMemo, useState } from "react";
import { Layers, Tag } from "lucide-react";
import {
  getServicesTaxonomy,
  type ServicesTaxonomyResponse,
} from "../../services/servicesCatalogService";
import useAuthStore from "../../store/authStore";

interface TechnicianServiceCategoriesSelectProps {
  value: string;
  onChange: (value: string) => void;
  selectedServiceType: string;
  onServiceTypeChange: (serviceType: string) => void;
}

export default function TechnicianServiceCategoriesSelect({
  value,
  onChange,
  selectedServiceType,
  onServiceTypeChange,
}: TechnicianServiceCategoriesSelectProps) {
  const { user } = useAuthStore();
  const [taxonomy, setTaxonomy] = useState<ServicesTaxonomyResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState(false);

  useEffect(() => {
    let isMounted = true;
    setLoading(true);
    setLoadError(false);
    getServicesTaxonomy(user?.tenant_id)
      .then((data) => {
        if (isMounted) setTaxonomy(data);
      })
      .catch(() => {
        if (isMounted) setLoadError(true);
      })
      .finally(() => {
        if (isMounted) setLoading(false);
      });

    return () => {
      isMounted = false;
    };
  }, [user?.tenant_id]);

  const categorySet = useMemo(() => {
    const categories = Object.values(taxonomy?.categories_by_type || {}).flat();
    return new Set(categories);
  }, [taxonomy]);

  const selectedCategories = useMemo(() => {
    if (!value || categorySet.size === 0) return [];
    return [...new Set(value.split(",").map((item) => item.trim()).filter((item) => categorySet.has(item)))];
  }, [categorySet, value]);

  // Existing profiles may contain service types and issue names in the skills
  // field. Keep only catalog categories when the catalog is available.
  useEffect(() => {
    if (!taxonomy || !value.trim()) return;
    const normalized = selectedCategories.join(", ");
    if (normalized !== value.split(",").map((item) => item.trim()).filter(Boolean).join(", ")) {
      onChange(normalized);
    }
  }, [onChange, selectedCategories, taxonomy, value]);

  const availableCategories = selectedServiceType
    ? taxonomy?.categories_by_type[selectedServiceType] || []
    : [];

  const toggleCategory = (category: string) => {
    const next = selectedCategories.includes(category)
      ? selectedCategories.filter((item) => item !== category)
      : [...selectedCategories, category];
    onChange(next.join(", "));
  };

  const handleServiceTypeChange = (serviceType: string) => {
    onServiceTypeChange(serviceType);
    const categoriesForType = taxonomy?.categories_by_type[serviceType] || [];
    const retainedCategories = selectedCategories.filter((category) =>
      categoriesForType.includes(category),
    );
    onChange(retainedCategories.join(", "));
  };

  return (
    <div style={{ display: "grid", gap: 10, width: "100%" }}>
      <div
        style={{
          padding: "12px 14px",
          border: "1px solid #E2E8F0",
          borderRadius: 10,
          background: "#F8FAFC",
        }}
      >
        <div style={{ display: "flex", alignItems: "center", gap: 7, marginBottom: 10, color: "#0F172A", fontSize: 12, fontWeight: 700 }}>
          <Layers size={14} color="#059669" />
          <span>Choose service type and categories</span>
        </div>

        <label style={{ display: "grid", gap: 5, color: "#475569", fontSize: 11, fontWeight: 600 }}>
          Service Type
          <select
            value={selectedServiceType}
            onChange={(event) => handleServiceTypeChange(event.target.value)}
            disabled={loading || !taxonomy?.service_types.length}
            style={{ width: "100%", padding: "9px 10px", border: "1px solid #CBD5E1", borderRadius: 7, background: "#FFFFFF", color: "#1E293B", fontSize: 13 }}
          >
            <option value="">{loading ? "Loading service types..." : "Select service type..."}</option>
            {(taxonomy?.service_types || []).map((serviceType) => (
              <option key={serviceType} value={serviceType}>{serviceType}</option>
            ))}
          </select>
        </label>

        {selectedServiceType && (
          <div style={{ marginTop: 12 }}>
            <div style={{ marginBottom: 7, color: "#475569", fontSize: 11, fontWeight: 600 }}>
              Categories for {selectedServiceType}
            </div>
            {availableCategories.length ? (
              <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(190px, 1fr))", gap: 7 }}>
                {availableCategories.map((category) => {
                  const checked = selectedCategories.includes(category);
                  return (
                    <label
                      key={category}
                      style={{ display: "flex", alignItems: "center", gap: 8, padding: "8px 10px", border: `1px solid ${checked ? "#6EE7B7" : "#D7E1EA"}`, borderRadius: 7, background: checked ? "#ECFDF5" : "#FFFFFF", color: "#334155", fontSize: 12, cursor: "pointer" }}
                    >
                      <input
                        type="checkbox"
                        checked={checked}
                        onChange={() => toggleCategory(category)}
                        style={{ accentColor: "#059669" }}
                      />
                      {category}
                    </label>
                  );
                })}
              </div>
            ) : (
              <p style={{ margin: 0, color: "#64748B", fontSize: 12 }}>No categories are available for this service type.</p>
            )}
          </div>
        )}

        {loadError && (
          <p role="alert" style={{ margin: "8px 0 0", color: "#B42318", fontSize: 12 }}>
            Could not load the organization service catalog. Please try again later.
          </p>
        )}
      </div>

      {selectedCategories.length > 0 && (
        <div style={{ display: "flex", flexWrap: "wrap", gap: 6 }}>
          {selectedCategories.map((category) => (
            <span key={category} style={{ display: "inline-flex", alignItems: "center", gap: 5, padding: "4px 9px", border: "1px solid #A7F3D0", borderRadius: 999, background: "#ECFDF5", color: "#065F46", fontSize: 12, fontWeight: 600 }}>
              <Tag size={12} /> {category}
            </span>
          ))}
        </div>
      )}
    </div>
  );
}
