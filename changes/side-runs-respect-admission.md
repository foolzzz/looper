### Fixed

- A pinned gate or background Manager side run waits for its provider's lease and for a frozen quota window before it starts, the same way the main-session turn it replaces does. The wait shows on the planner activity line for a gate, and on the Manager turn log for background work. A gate model's time limit starts after the account is free; a background turn's existing deadline still includes the wait. With no pin, behavior is unchanged.
