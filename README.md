# Board Reporting API

The board portal uses five routes under /api/v1. The checked-in contracts/v1/openapi.json defines their payloads and status codes.

| Route | Entra app role | Behavior |
|---|---|---|
| POST /runs | Reports.Generate | Accept a reporting window and return 202 with a stable run ID and Location. |
| GET /runs/{run_id} | Reports.Generate | Read status, validation reason and the X-Manifest-Hash response header. |
| POST /runs/{run_id}/resume | Reports.Generate | Retry failed work or supply corrected input for a blocked or failed run. |
| GET /editions | Reports.Read | List published revision history. latest=true returns one per report type. period_type filters it. |
| GET /editions/{edition_id}/files/{format} | Reports.Read | Stream the published XLSX or PPTX from private Blob Storage. |

Both POSTs require Idempotency-Key. The same operator can replay the same key and payload to recover the run ID. Reusing the key for another operation returns 409. Resume accepts expected_manifest from the status header and either a replacement digest or null. A blocked run requires a replacement. Run IDs and edition IDs are opaque to clients. Use download_path from the catalog.

## Input manifests and job dispatch

For each reporting window, put the RS-08 input manifest in the private input container at manifests/{kind}/{period-from}_{period-through}_{comparison-from}_{comparison-through}.json. Each workbook and the Products file must carry a Blob version ID. Start snapshots the normalized manifest in MongoDB. For a correction, upload the replacement under manifests/by-sha256/{digest}.json, where digest is the supervisor's SHA-256 of its normalized manifest. The API checks the digest and both period windows.

The api_commands collection holds the idempotency receipt, pinned inputs and outstanding launch together. Every API replica can dispatch due work. Claims expire after three minutes and launch failures back off to a maximum of 60 seconds between attempts. The API uses the merged supervisor package to prepare run reservations and corrections. It launches the existing supervisor job as report-supervisor resume RUN_ID. A lost launch acknowledgment may start a second ACA execution. The supervisor lease and immutable publication guard the same run in that case. Configure at least one API replica so pending work continues draining without incoming HTTP traffic.

## Runtime configuration

Use Python 3.14 and uv or run the built container on port 8080. The entrypoint is uvicorn reporting_system_api.app:create_app --factory. GET /ready is an unauthenticated process readiness check.

| Setting | Purpose |
|---|---|
| MONGODB_URI, MONGODB_DATABASE | Same classic MongoDB replica set and database as the supervisor. |
| INPUT_CONTAINER_URL, OUTPUT_CONTAINER_URL | Private manifest input and board output containers. |
| AZURE_SUBSCRIPTION_ID, JOB_RESOURCE_GROUP, JOB_NAME, JOB_CONTAINER | Registered ACA Job and supervisor container to launch. |
| AZURE_CLIENT_ID | Optional user-assigned managed identity client ID. |
| ENTRA_TENANT_ID, ENTRA_AUDIENCE | Single-tenant Entra v2 issuer and reporting API application client ID. |
| ENTRA_SCOPE | Delegated API scope name. Defaults to access_as_user. |

Assign the API identity Blob read access on the two containers and read/start access on the configured job. Configure the Entra API for v2 access tokens, expose the delegated scope to the portal and assign Reports.Read and/or Reports.Generate as appropriate. For application callers enable the idtyp access-token claim and assign an application role. Each route checks its own role. Catalog access and downloads use MongoDB and Blob Storage without contacting the supervisor, inference VM or Azure job control plane.

## Verification

Run uv sync --locked and uv run --locked pytest from the repository root. CI sets RS_MONGO to a replica set, RS_BLOB to an Azurite connection string and RS_REFERENCE_ARCHIVE to the merged supervisor's H1 workbook ZIP. The integration suite signs local RSA tokens, exercises the HTTP routes, simulates a failed ACA launch, runs the real supervisor with a local inference selector, and checks both downloaded files against the supervisor's published hashes.

## HR reporting manifests

Start requests keep the existing HTTP body and manifest lookup path. The resolved JSON must now have integer schema_version 2 and immutable workbook pins for Sales, Production and HR. Include a closed HR workbook for each month in the reporting or comparison window. The API returns the canonical digest in X-Manifest-Hash.

A correction uses the existing resume endpoint, expected digest and content-addressed replacement manifest. The replacement must keep the original version, kind and windows. Historical runs keep their original four-package pins and existing catalog downloads. To reissue a two-department edition with HR, submit a new run.
