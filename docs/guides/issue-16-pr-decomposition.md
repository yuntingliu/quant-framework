# Issue #16 review and proposed PR boundaries

PR #46 currently combines the personal configuration interface, transactional storage, durable activation, runtime ownership, and configuration transfer. The verified reconciliation preserves the submitted commits and upstream #38. The proposed decomposition requires new, independently reviewable changes based on upstream `19256022`. Issue #11's PR #29 remains open at `ae33f9f` with its adapter contracts awaiting review.

## Dependency graph

```mermaid
flowchart TD
  M[Upstream main including PR 38] --> A[PR A - JSON profiles and settings UI]
  A --> B[PR B - Sanitized export and read-only preview]
  B --> C[PR C - Inactive SQLite foundation and offline preparation]
  C --> D[PR D - Durable ownership, runtime integration and atomic transfer]
  E[Accepted PR 29 adapter contracts] --> D
```

The ordered graph is a proposed delivery sequence. Each new PR would have its own normal entry points, tests, and documented supported behavior. The final candidate demonstrates the combined behavior, and the extraction work remains to be done.

## A. JSON profiles and settings UI

Use the historical JSON changes in `71b55fd`, `10583b8`, and `bb893c4` as starting points. Deliver named profiles, active selection, explicit updates and clearing, connection tests, RQData job settings, and the profile UI. Preserve upstream Agent safeguards from the first branch.

- Backend files include `alphalab/dataio/rq_profiles.py`, `alphalab/dataio/providers/rq.py`, `alphalab/dataio/recipes.py`, `alphalab/utils/private_settings.py`, `apps/api/routers/{data_source_profiles,model_providers,search_providers}.py`, `apps/api/services/{data_source_profile_service,data_sync_service,model_provider_service,search_provider_service}.py`, and their registration in `apps/api/main.py`.
- Node files include the JSON portions of `integrations/conexus/{model-providers,web-search,local-host}.mjs`.
- UI files include `apps/desktop/src/components/{ModelProviderSettings,SearchProviderSettings}.tsx`, `configuration/{ProfileSettings,ConfigurationControls}.tsx`, and the profile methods of `apps/desktop/src/lib/configuration-api.ts`. Extract the profile-facing portions of the UI tests and dependencies from `1d1dcdc`.
- Tests include `tests/api/test_{data_source_profiles,model_providers,search_providers,search_provider_service,backend_smoke}.py`, the RQData provider, recipe and runtime-sync suites, the JSON portions of the Node runtime tests, the profile UI cases, and the upstream research-policy tests.

This is the most suitable first independently mergeable feature. The historical JSON code can serve as the base for rebuilding against `main`. The current routers import `configuration_binding_service`, which imports the SQLite store, backend and Agent connection classes. The current model and search services also import the maintenance lease and Node reads import `configuration-authority.mjs`. Extract the JSON-only routes and readers with their native writer coordination. Move the relevant parts of that coordination into A where necessary. A's completion criterion is a working JSON configuration UI and runtime without a SQLite installation. Building and testing the extracted branch is still required.

## B. Sanitized export and non-mutating preview

Start from `606e592` for strict transfer schema and legacy schema conversion. Extract read-only comparison and response projection from `1b766ee`. Preserve portable schema v1, credential allowlists, profile identity checks, reference validation, and explicit selection intent. The UI displays the privacy warning for account and server metadata.

- Files include `apps/api/services/configuration_schema.py`, the read-only parts of `configuration_transfer_service.py` and `apps/api/routers/configuration_transfer.py`, the applicable transfer API methods and `configuration/{ConfigurationTransfer,TransferPreview}.tsx`, plus `docs/guides/configuration-transfer.md` and router registration.
- Tests include `tests/api/test_configuration_schema.py`, JSON export/preview and HTTP credential canary cases from `test_configuration_transfer.py`, and export/preview UI interactions.

B depends on A's JSON read and write coordination. The current transfer service directly imports `configuration_store`, `configuration_backend`, `configuration_transfer_plans`, `configuration_migration_service`, and `configuration_profile_service`. The JSON snapshot path also calls migration preparation and checks any staged SQLite store's credential history. Extract a backend-independent JSON snapshot interface using A's common locking and validate all three documents from one logical snapshot. Separate the pure preview calculation from receipt publication and SQLite application. No SQLite receipt or apply/rollback UI belongs in B's active routes. B can be independently mergeable after that extraction and a full JSON regression. It cannot build from current `main` as a direct cherry-pick of `1b766ee`.

## C. Inactive SQLite storage and offline preparation

Use `ed4bfa8`, `baa2c97`, `4d29d32`, and `483926c` as the storage, Node reader, inactive Python binding and migration foundations. Bring forward relevant safety corrections through `7ab8235`. Deliver explicit initialization, coherent generations, revision conflicts, read-only interoperability, crash recovery, offline migration and activation preparation under the maintenance lease.

- Files include `alphalab/utils/configuration_{store,maintenance,deployment,decision}.py`, `apps/api/services/configuration_{profile,migration,decision,recovery}_service.py`, `integrations/conexus/configuration-{store,store-worker,decision}.mjs`, `scripts/{migrate_configuration,recover_configuration}.py`, and applicable storage, migration, recovery and deployment guides.
- Tests include `tests/test_configuration_store.py`, `tests/api/test_configuration_{profile_service,migration_service,decision,recovery,deployment}.py`, `tests/conexus-configuration-{store,decision}.test.mjs` and their bridge fixtures. Pull their dependencies from the earlier isolated commits and test actual process failures and independent installations.

C depends on A's maintenance exclusion and B's validation/projection interface. The low-level store is reusable independently. The final `configuration_migration_service` imports `OfflineInstallation` and profile services. The activation service imports the backend, decision service, migration and profile services, and the committed decision triggers production owner enforcement. Extract offline preparation and the validation portion of `configuration_activation_service.py` into C. Keep effective committed-authority publication unavailable until D supplies all readers, owners and shutdown safeguards. C is complete as an inactive foundation, with migration and preparation supported and production SQLite selection unavailable. This extraction requires tests that prove existing JSON operation alongside a staged store. Current activation cannot be cherry-picked standalone on `main`.

## D. Ownership, Agent integration, durable activation and transfer apply

D depends on A/B/C, the reconciled #38 policy, and the accepted #29 adapter contracts. Integrate the remaining runtime ownership and per-job credential capture, the actual committed activation operation, and B's missing atomic import apply and logical rollback. The latter requires C's coherent revisions and the final authority and credential-history checks.

- Python files include `alphalab/utils/configuration_{backend,authority,owner,agent,agent_http,transfer_plans}.py`, `alphalab/local_agent.py`, `alphalab/dataio/configuration_execution.py`, runtime/sync/recipe/provider adapters, `apps/api/configuration_app.py`, `apps/api/config.py`, `apps/api/main.py`, `apps/api/services/configuration_{activation,agent_transport,binding,data,production,runtime,transfer}_service.py`, the configuration and Conexus routers, `data_sync_service.py`, `agent_run_service.py`, and `scripts/activate_configuration.py`.
- Node files include `integrations/conexus/configuration-{agent-auth,agent-host,authority,backend,runtime}.mjs`, the remaining integration in `local-host.mjs`, `model-providers.mjs`, and `web-search.mjs`, and the installed upstream research authorization and completion policy. Keep the authenticated approval dispatch path and configured completion/search callbacks. Incorporate the remaining UI apply/rollback controls and receipt handling from B's transfer components.
- Tests include the Python and Node backend, authority, activation, owner authentication, runtime, RQ execution, and complete configuration transfer suites, the real local Agent and committed-bundle integration cases, and the full desktop suite. Recheck the accepted #29 contracts and run the actual bundled core tests. Use the existing deployment and recovery acceptance tests for the active installation boundary.

D is the point at which the whole application may select committed SQLite. Keep logical rollback distinct from native journal recovery and historical backup restore. The combined implementation passed hosted tests at `4ad287c`, and new branches would need their own evidence after extraction and after #29 merges. The remaining production qualification caveats include real deployments, actual provider services and packaged Electron. The four PRs have yet to be constructed.

## Reviewability of the tests

`tests/test_configuration_store.py` contains shared native-document setup, safe-error and hostile-exception helpers, and top-level spawn targets used by both concurrency and journal-recovery cases. Schema conversion and offline migration already have separate API test modules. Breaking the storage tests into additional modules would move the shared multiprocessing entry points and require platform-sensitive collection and process regression checks. Defer that organizational refactor to the proposed C extraction. This keeps the current tested regression inventory intact.

`tests/api/test_configuration_transfer.py` also shares activation, disposable ownership and production API lifespan fixtures between preview, application, rollback and deliberate-failure tests. Its natural split follows the B/D extraction, with the read-only tests kept with the API available in B and the transactional cases retained in D. Moving those tests now would add churn to the review correction without establishing independent functionality.
