# Invariants

System-wide rules. Every blueprint respects them and every review checks them. Keep this file on one screen; a rule that needs a paragraph belongs in an ADR.

Format: `INV-NN` · rule · why.

## Generic

- **INV-01** · No change outside the blueprint's listed nav nodes without a scope note in `worklog.md` · keeps diffs reviewable and nav accurate.
- **INV-02** · No edits to paths listed under No-go zones in `project.md` · those are generated, vendored or owned elsewhere.
- **INV-03** · No secrets or tokens anywhere, and no machine-specific absolute paths in source code (the profile and docs may name local paths) · the code travels.
- **INV-04** · Every new public API has a caller or a test in the same blueprint · unused surface rots.

## Project

Add project rules here during init or when a review issue repeats. Unreal examples:

<!--
- **INV-10** · No GPU readback on the game thread · stalls the frame.
- **INV-11** · All render passes go through RDG · lifetime and barriers stay correct.
- **INV-12** · No editor-only code in runtime modules · packaged builds fail.
-->
