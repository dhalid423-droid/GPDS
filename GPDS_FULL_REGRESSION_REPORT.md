# GPDS Full Regression Report

## Suite
`tests/test_production_suite.py` — 15 tests — **OK** (82.73s)

## Tests
1. test_pep440_pre_dev_post_ordering — PASS
2. test_parse_requirement_edge_cases — PASS
3. test_markers_and_extras_filtering — PASS
4. test_conflict_backtracking_env_a_vs_env_b — PASS
5. test_parent_directory_isolation_and_data_files_and_namespace — PASS
6. test_abi_wheel_tag_guard — PASS
7. test_standalone_venv_integration_without_pythonpath — PASS
8. test_pip_workflow_inside_venv_and_ref_upgrade_cleanup — PASS
9. test_pip_backend_fallback_when_uv_absent — PASS
10. test_setup_backup_preservation_and_cli_exit_codes — PASS
11. test_concurrent_store_installs_and_db_wal — PASS
12. test_pip_hook_version_guard_and_upgrade_refs — PASS
13. test_security_path_traversal_and_error_recovery — PASS
14. test_pip_hook_and_cli_import_on_python_312 — PASS
15. test_home_falls_back_to_userprofile_without_localappdata — PASS

## Additional manual tests
- env-a/b/c NumPy isolation — PASS
- pip list/show/freeze/check/upgrade/uninstall — PASS
- fresh terminal integration — PASS
- clean-venv wheel install — PASS
- gpds verify (59 packages) — PASS
- twine check — PASS

## Blocked
- PyPI publication (authorization).
