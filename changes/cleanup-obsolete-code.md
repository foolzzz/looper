### Internal

- **Dead-code and historical-fixture cleanup**: remove the orphaned `looper/agents/layer_effort.py` module, its test and six unused historical parity/seed fixtures, along with zero-caller Python helpers/constants/imports, a duplicate `ManagerAgent.name` property and unused `web/src/` exports. No runtime behavior changes.
