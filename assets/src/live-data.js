// Live readings come from the sensor ingestion API on the same host.
//   /cam/             -> production database
//   /cam/?source=dev  -> development (test) database, test_mode records included
const API_ROOTS = {
  live: "/cam/api/v1",
  dev: "/cam/dev/api/v1",
};

export const REFRESH_INTERVAL_MS = 5 * 60 * 1000;

export function dataSource(search = globalThis.location?.search ?? "") {
  return new URLSearchParams(search).get("source") === "dev" ? "dev" : "live";
}

export function dashboardUrl(source = dataSource()) {
  const url = `${API_ROOTS[source]}/dashboard`;
  return source === "dev" ? `${url}?include_test=true` : url;
}

// Every published reading for one node as CSV (the API picks the first node
// with data when nodeId is not given). Test data only on the dev source.
export function historyCsvUrl(source = dataSource(), nodeId = null) {
  const params = new URLSearchParams({ format: "csv" });
  if (nodeId) params.set("node_id", nodeId);
  if (source === "dev") params.set("include_test", "true");
  return `${API_ROOTS[source]}/history?${params.toString()}`;
}

export async function fetchDashboard(source = dataSource(), fetchImpl = globalThis.fetch) {
  const response = await fetchImpl(dashboardUrl(source), {
    headers: { Accept: "application/json" },
    cache: "no-store",
  });
  if (!response.ok) throw new Error(`Dashboard API returned ${response.status}`);
  const body = await response.json();
  if (!body || !Array.isArray(body.nodes)) throw new Error("Dashboard API returned an unexpected body");
  return body;
}
