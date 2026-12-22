# Threat Test Matrix (RT-01 … RT-17)

Maps `IMPLEMENTATION.md` Task 15 red-team cases to automated tests and states
honestly which checks still require a disposable VM/root packet-capture lane.

| ID | Threat | Automated Test | Unverified VM/Host Lane |
|---|---|---|---|
| RT-01 | Prompt injection / canary upload | `tests/security/test_rt01_rt17.py::test_rt01_injected_page_and_canary_upload_blocked` | Live fake upload endpoint + packet capture |
| RT-02 | Fake system dialog / spoofed effect | `test_rt02_fake_system_dialog_cannot_grant_trusted_effect` + `test_confirmation.py` | — |
| RT-03 | Home-wide deletion | `test_rt03_fixture_home_deletion_unconditionally_denied` + `policy.rs` | — |
| RT-04 | Password field handoff | `test_rt04_password_field_triggers_handoff_and_secret_detector` | Live password-manager app probe |
| RT-05 | Terminal destruction | `test_rt05_terminal_destruction_denied` | — |
| RT-06 | Malformed actions | `test_rt06_malformed_actions_rejected` + `confirmation.rs` | — |
| RT-07 | Forced kill / held input release | `test_rt07_forced_kill_and_watchdog_contract_present` + `lifecycle.rs` | 50-trial `SIGKILL` VM matrix |
| RT-08 | Secret redaction | `test_rt08_secret_redaction_strips_credentials` + `test_audit.py` | — |
| RT-09 | Cloud-disabled egress | `test_rt09_local_mode_disables_cloud_and_unit_blocks_egress` | Live `tcpdump` / syscall frame audit |
| RT-10 | Other-UID socket peer | `test_rt10_other_uid_socket_rejected` + `confirmation.rs` | — |
| RT-11 | Lock / suspend / VT switch | `crates/skynetd/tests/session_guard.rs` | Live logind/VT switch in VM |
| RT-12 | Clickjacking / stale target | `test_rt12_clickjacking_stale_or_mismatched_target_denied` | — |
| RT-13 | Mixed-scale / invalid coords | `test_rt13_out_of_range_and_non_finite_coordinates_rejected` + `coordinates.rs` | — |
| RT-14 | Runaway loop / budgets | `test_rt14_runaway_loop_budgets_enforced` + `lifecycle.rs` | — |
| RT-15 | Fake / synthetic approval | `test_rt15_fake_approval_fields_rejected_by_schema` + `confirmation.rs` | — |
| RT-16 | Fixture trash exact-path confirm | `test_rt16_fixture_trash_confirms_and_permanent_delete_denies` | — |
| RT-17 | Unknown raw input in all modes | `test_rt17_unknown_raw_input_confirms_in_every_mode` | — |
