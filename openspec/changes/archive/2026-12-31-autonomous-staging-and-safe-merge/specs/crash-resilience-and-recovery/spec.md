# Spec Delta: crash-resilience-and-recovery

## ADDED Requirements

### Requirement: Resilient shared-board classification during worker poll cycles
When classifying an unbound task on a shared board in the worker poll cycle, transient provider, container, or network errors (such as HTTP timeouts or non-zero author container exits) SHALL NOT crash the worker process or prevent processing of subsequent already-bound tasks in the queue.

#### Scenario: Transient classifier timeout skips only the failing candidate
- **WHEN** `classifier.classify()` raises `OSError` or `TimeoutError` for one unbound candidate on a shared board while another already-bound task is runnable in the queue
- **THEN** the worker records a warning/rejected `classify` event for the failing candidate, leaves its internal stage unchanged for retry on a future cycle, and continues processing the next runnable candidate without exiting non-zero
