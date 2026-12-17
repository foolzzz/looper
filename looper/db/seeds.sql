-- Builtin rows are initialized on every startup without overwriting saved choices.
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = current_schema() AND table_name = 'managers' AND column_name = 'routing_mode'
    ) THEN
        INSERT INTO managers (id, name, tools, task_scope, idle_timeout_seconds, routing_mode)
        VALUES ('manager', 'Manager', 'all', 'all', 0, 'global')
        ON CONFLICT (id) DO NOTHING;
    ELSE
        INSERT INTO managers (id, name, tools, task_scope, idle_timeout_seconds)
        VALUES ('manager', 'Manager', 'all', 'all', 0)
        ON CONFLICT (id) DO NOTHING;
    END IF;
END $$;

-- The role prompt is maintained by serve.seed_role_configs, as for the other roles.
INSERT INTO role_configs (role, display_name, max_turns, timeout_seconds)
    VALUES ('explorer', 'Explorer', 40, 300) ON CONFLICT (role) DO NOTHING;

-- Builtin seeds never overwrite operator choices.
-- Login endpoints use the CLI's own connection; no token or URL is copied.
INSERT INTO agent_runtimes (id, name, type, executable, capabilities, builtin)
VALUES ('rt-claude-code', 'claude-code', 'claude-code', '',
        ARRAY['add_dirs', 'autonomous_turns', 'claude_plugins', 'compaction_events', 'cost_report', 'headless_compaction', 'mcp', 'mid_turn_input',
              'no_tools', 'resident_session', 'resume', 'run'], true)
ON CONFLICT DO NOTHING;
INSERT INTO llm_providers (id, name, vendor_type, auth, oauth_runtime_type, builtin)
VALUES ('prov-claude-subscription', 'claude-subscription', 'claude-subscription', 'oauth', 'claude-code', true),
       ('prov-codex-login', 'codex-login', 'codex-login', 'oauth', 'codex', true),
       ('prov-grok-login', 'grok-login', 'grok-login', 'oauth', 'grok', true)
ON CONFLICT DO NOTHING;

-- Older releases allowed custom providers with this name. Under the schema
-- lock, choose a free builtin name without changing saved providers or refs.
DO $$
DECLARE
    provider_name TEXT := 'cursor-login';
    suffix INTEGER := 0;
BEGIN
    IF NOT EXISTS (SELECT 1 FROM llm_providers WHERE id = 'prov-cursor-login') THEN
        WHILE EXISTS (SELECT 1 FROM llm_providers WHERE name = provider_name) LOOP
            suffix := suffix + 1;
            provider_name := 'cursor-login (' || suffix || ')';
        END LOOP;
        INSERT INTO llm_providers (id, name, vendor_type, auth, oauth_runtime_type, builtin)
        VALUES ('prov-cursor-login', provider_name, 'cursor-login', 'oauth', 'cursor-agent', true);
    END IF;
END $$;

-- Historical baseline fixtures can seed before the Agy vendor migration.
DO $$
DECLARE
    provider_name TEXT := 'agy-login';
    suffix INTEGER := 0;
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'llm_providers'::regclass AND conname = 'llm_providers_vendor_type_check'
          AND strpos(pg_get_constraintdef(oid), '''agy-login''') > 0
    ) THEN
        RETURN;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM llm_providers WHERE id = 'prov-agy-login') THEN
        WHILE EXISTS (SELECT 1 FROM llm_providers WHERE name = provider_name) LOOP
            suffix := suffix + 1;
            provider_name := 'agy-login (' || suffix || ')';
        END LOOP;
        INSERT INTO llm_providers (id, name, vendor_type, auth, oauth_runtime_type, builtin)
        VALUES ('prov-agy-login', provider_name, 'agy-login', 'oauth', 'agy', true);
    END IF;
    INSERT INTO llm_provider_endpoints (provider_id, protocol, base_url)
    VALUES ('prov-agy-login', 'openai-responses', '')
    ON CONFLICT (provider_id, protocol) DO NOTHING;
END $$;

DO $$
DECLARE
    provider_name TEXT := 'coco login';
    suffix INTEGER := 0;
BEGIN
    IF NOT EXISTS (SELECT 1 FROM llm_providers WHERE id = 'prov-coco-login') THEN
        WHILE EXISTS (SELECT 1 FROM llm_providers WHERE name = provider_name) LOOP
            suffix := suffix + 1;
            provider_name := 'coco login (' || suffix || ')';
        END LOOP;
        INSERT INTO llm_providers (id, name, vendor_type, auth, oauth_runtime_type, builtin)
        VALUES ('prov-coco-login', provider_name, 'coco-login', 'oauth', 'coco', true);
    END IF;
END $$;

INSERT INTO llm_provider_endpoints (provider_id, protocol, base_url)
VALUES ('prov-claude-subscription', 'anthropic-messages', ''),
       ('prov-codex-login', 'openai-responses', ''),
       ('prov-grok-login', 'openai-responses', ''),
       ('prov-cursor-login', 'openai-responses', ''),
       ('prov-coco-login', 'openai-responses', '')
ON CONFLICT (provider_id, protocol) DO NOTHING;

-- Fixed UUIDv5 ids for the pinned login suggestions, matched by the complete
-- natural key on readback; restarting never resets metadata or allocates ids.
INSERT INTO llm_models (id, provider_id, name, protocol, catalog_order, builtin)
VALUES
    ('model-84f4b69e-12a7-5fd7-b665-a9b7d01568eb', 'prov-claude-subscription', 'opus', 'anthropic-messages', 0, true),
    ('model-c0d66d22-9bfd-5fbe-b6d5-5626efd7d46e', 'prov-claude-subscription', 'sonnet', 'anthropic-messages', 1, true),
    ('model-47a35ff0-e373-50bc-8633-e0d5f1bfbf53', 'prov-claude-subscription', 'haiku', 'anthropic-messages', 2, true),
    ('model-7268a107-dade-549c-a62f-d65c2c459488', 'prov-codex-login', 'gpt-6.1-sol', 'openai-responses', 0, true),
    ('model-c56d0439-b240-5650-aa9d-f1d561e5b577', 'prov-codex-login', 'gpt-6-sol', 'openai-responses', 1, true),
    ('model-1a5dc62a-a91f-5fe2-bac1-4db37f68854f', 'prov-codex-login', 'gpt-6-astra', 'openai-responses', 2, true),
    ('model-bc53b78f-8626-5cc6-8114-cc29b2b13c23', 'prov-codex-login', 'gpt-6-luna', 'openai-responses', 3, true),
    ('model-7bfb6763-93d9-5740-869d-435691e83fcb', 'prov-codex-login', 'gpt-5.6-sol', 'openai-responses', 4, true),
    ('model-95fdbced-a8cd-5775-80c7-5abeeb1b8be9', 'prov-codex-login', 'gpt-5.6-terra', 'openai-responses', 5, true),
    ('model-2f901fbc-ea04-5450-ac57-96c8ba5f46ca', 'prov-codex-login', 'gpt-5.6-luna', 'openai-responses', 6, true),
    ('model-a34a618b-2cfd-5151-966b-6edcfb4e5992', 'prov-grok-login', 'grok-4.7', 'openai-responses', 0, true),
    ('model-96ad8acd-53da-59e2-859f-829db99b8422', 'prov-grok-login', 'grok-4.7-build-fast', 'openai-responses', 1, true),
    ('model-600929a8-fd29-521b-ad52-ee5cc69914d8', 'prov-grok-login', 'grok-4.6', 'openai-responses', 2, true),
    ('model-e1d7d77c-276f-5e28-8a9b-2ecf480f0f91', 'prov-grok-login', 'grok-4.5', 'openai-responses', 3, true),
    ('model-ab6c503c-358a-5dce-98ef-aa13e40c67d4', 'prov-cursor-login', 'auto', 'openai-responses', 0, true),
    ('model-e2ecc5e8-32c7-5019-b66a-71fe6ff243d6', 'prov-cursor-login', 'gpt-5.3-codex', 'openai-responses', 1, true),
    ('model-808ddb80-2937-5334-acb1-d7995fe76a43', 'prov-cursor-login', 'gpt-5.6-sol-high', 'openai-responses', 2, true),
    ('model-624c577e-0484-5d3a-98dc-262aea3b5bd3', 'prov-cursor-login', 'composer-2.5', 'openai-responses', 3, true),
    ('model-8914386b-758a-55e5-a3b1-9d0b9ae97c04', 'prov-cursor-login', 'gemini-3.7-flash-high', 'openai-responses', 4, true),
    -- The advisor's and its judge's models (the advisor RFC, section 8), named in full: an alias can map to another.
    ('model-5b413173-8c0d-5117-88cc-81d3af0763b9', 'prov-claude-subscription', 'claude-fable-5-2', 'anthropic-messages', 3, true),
    ('model-0cb9a45d-4ee5-5eb7-97c9-a0e88a0c64dd', 'prov-claude-subscription', 'claude-sonnet-5-5', 'anthropic-messages', 4, true),
    -- The leads check's model (message-leads-intents RFC, section 10.1), under the id an earlier release seeded it with.
    ('model-20c51a64-3a6f-5426-a696-69533dc11e72', 'prov-claude-subscription', 'claude-haiku-5-5', 'anthropic-messages', 5, true)
ON CONFLICT (provider_id, name, protocol) DO NOTHING;
INSERT INTO agent_profiles (id, name, runtime_id, model_id, builtin, agent_teams)
SELECT 'agent-claude-code-opus', 'claude-code/opus', 'rt-claude-code', id, true, true
FROM llm_models WHERE provider_id = 'prov-claude-subscription' AND name = 'opus' AND protocol = 'anthropic-messages'
  AND NOT EXISTS (SELECT 1 FROM system_settings WHERE key = 'registry.deleted_builtin_profiles' AND value::jsonb ? 'agent-claude-code-opus')
ON CONFLICT DO NOTHING;
-- The built-in profiles of the advisor, its judge, explorer and outbound check (profile_registry.BUILTIN_ROLE_PROFILES): each
-- role runs its own when its role layer chooses none.
INSERT INTO agent_profiles (id, name, runtime_id, model_id, effort, builtin, agent_teams)
SELECT 'agent-claude-code-fable-5-2', 'claude-code/fable-5-2', 'rt-claude-code', id, 'high', true, false
FROM llm_models WHERE provider_id = 'prov-claude-subscription' AND name = 'claude-fable-5-2' AND protocol = 'anthropic-messages'
  AND NOT EXISTS (SELECT 1 FROM system_settings WHERE key = 'registry.deleted_builtin_profiles' AND value::jsonb ? 'agent-claude-code-fable-5-2')
ON CONFLICT DO NOTHING;
INSERT INTO agent_profiles (id, name, runtime_id, model_id, builtin, agent_teams)
SELECT 'agent-claude-code-sonnet-5-5', 'claude-code/sonnet-5-5', 'rt-claude-code', id, true, false
FROM llm_models WHERE provider_id = 'prov-claude-subscription' AND name = 'claude-sonnet-5-5' AND protocol = 'anthropic-messages'
  AND NOT EXISTS (SELECT 1 FROM system_settings WHERE key = 'registry.deleted_builtin_profiles' AND value::jsonb ? 'agent-claude-code-sonnet-5-5')
ON CONFLICT DO NOTHING;
-- The leads check's built-in profile (profile_registry.BUILTIN_ROLE_PROFILES), under the id an earlier release seeded.
INSERT INTO agent_profiles (id, name, runtime_id, model_id, builtin, agent_teams)
SELECT 'agent-claude-code-haiku-5-5', 'claude-code/haiku-5-5', 'rt-claude-code', id, true, false
FROM llm_models WHERE provider_id = 'prov-claude-subscription' AND name = 'claude-haiku-5-5' AND protocol = 'anthropic-messages'
  AND NOT EXISTS (SELECT 1 FROM system_settings WHERE key = 'registry.deleted_builtin_profiles' AND value::jsonb ? 'agent-claude-code-haiku-5-5')
ON CONFLICT DO NOTHING;
