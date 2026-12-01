"""Verify real APIM tenant boundaries using the local .env subscription mapping.

    python -m scripts.verify_gateway https://<deployed-backend>

Does not print keys or invoke any successful business action.
"""

import sys

import httpx

from app.config import settings

EXPECTED_AGENTS = {
    "contoso-retail": {"support-agent", "kb-agent"},
    "fabrikam-finance": {"treasury-agent"},
}


def main() -> None:
    if not settings.apim_gateway_url:
        raise RuntimeError("APIM_GATEWAY_URL is required")
    keys = settings.apim_tenant_keys
    with httpx.Client(base_url=settings.apim_gateway_url.rstrip("/"), timeout=60) as client:
        for headers in ({}, {"Ocp-Apim-Subscription-Key": "invalid-demo-key"}):
            response = client.get("/agents/agents", headers=headers)
            assert response.status_code == 401, f"invalid credentials accepted: {response.status_code}"
        print("PASS absent/invalid subscription keys rejected")
        for tenant, expected in EXPECTED_AGENTS.items():
            if not keys.get(tenant):
                raise RuntimeError(f"Missing APIM subscription key for {tenant}")
            other = next(t for t in EXPECTED_AGENTS if t != tenant)
            headers = {"Ocp-Apim-Subscription-Key": keys[tenant], "x-tenant-id": other}
            response = client.get("/agents/agents", headers=headers)
            assert response.status_code == 200, f"{tenant} list failed: HTTP {response.status_code}"
            agents = {agent["id"] for agent in response.json()}
            assert agents == expected, f"{tenant} saw wrong agents: {agents}"
            print(f"PASS {tenant}: product tenant overrides spoofed header")
            other_agent = sorted(EXPECTED_AGENTS[other])[0]
            response = client.post("/agents/invoke", headers=headers,
                                   json={"agent": other_agent, "message": "Hello."})
            assert response.status_code == 404, (
                f"{tenant} cross-tenant agent access was not rejected: HTTP {response.status_code}"
            )
            print(f"PASS {tenant}: cross-tenant agent lookup rejected")
        if len(sys.argv) > 1:
            response = client.get(f"{sys.argv[1].rstrip('/')}/api/gateway/agents",
                                  headers={"x-tenant-id": "contoso-retail"})
            assert response.status_code == 401, f"backend accepted no gateway secret: {response.status_code}"
            print("PASS direct backend access without gateway secret rejected")


if __name__ == "__main__":
    main()
