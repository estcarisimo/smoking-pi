# AdGuard Home is the DNS server; the supervisor (main.py) is the fallback
# around it. The binary is AdGuard's own static build, copied from the
# official image at a pinned version. adguard.ADGUARD_VERSION and
# SCHEMA_VERSION travel with this line (a test fails otherwise), and a schema
# bump is one-way: read docs/upgrades.md, *AdGuard Home*, before changing it.
FROM adguard/adguardhome:v1.0.0 AS adguard

FROM python:3.15-slim

WORKDIR /app

COPY --from=adguard /opt/adguardhome/AdGuardHome /opt/adguardhome/AdGuardHome
# Build context is `shared/` so the image can copy shared/modules/common (the
# AS lookup: originet's routing table and CAIDA's AS2Org names).
COPY modules/dns-observer/pyproject.toml ./
COPY modules/dns-observer/*.py ./
COPY modules/common/*.py ./common/
COPY modules/common/data/ ./common/data/

RUN pip install --no-cache-dir . \
    && mkdir -p /opt/adguardhome/conf /opt/adguardhome/work /var/lib/dns-observer \
    && chmod 700 /opt/adguardhome/conf /opt/adguardhome/work

# conf: AdGuard's YAML (merged by the supervisor on each start).
# work: AdGuard's query log and statistics. state: status.json.
VOLUME ["/opt/adguardhome/conf", "/opt/adguardhome/work", "/var/lib/dns-observer"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD ["python", "status.py", "--check"]

CMD ["python", "main.py"]
