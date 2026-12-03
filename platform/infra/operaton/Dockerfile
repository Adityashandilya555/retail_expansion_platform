# Z-Matrix Operaton engine (S1-02 #11, 2.2.2 since #67): the official image, REST only, configured by default.yml. No engine code changes.
# Digest = the multi-arch index of operaton/operaton:2.2.2 (linux/amd64 + linux/arm64), not a single-platform manifest.
FROM operaton/operaton:2.2.2@sha256:5e6fcf15868877232b93a6313cc39c59f499f47c10b774d62c721e6acbe38b32
COPY default.yml upgrade.sql /operaton/configuration/
# Already the base image's user; stated so readers and scanners don't have to know that.
USER operaton
# operaton.sh keeps tini, maps DB_* to SPRING_DATASOURCE_*, waits for WAIT_FOR, then passes --rest to run.sh. With --rest,
# neither the legacy webapps, webapps-neo (new in 2.2, served at /) nor Swagger UI start, whatever their env vars say.
CMD ["./operaton.sh", "--rest"]
