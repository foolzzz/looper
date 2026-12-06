### Fixed

- Settlement records and by-model cost views use a model reported later in the run when the init event omits it. If the runtime reports no model, runs with evidence of a model call or spend use the launch model. Runs that fail before calling a model, including those that emit an error result without usage, rebuild in the cost guard ledger as known zero spend.
