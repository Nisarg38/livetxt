# Application compatibility milestones

Use upstream examples for routine regressions. For a release candidate freeze five application revisions and the candidate revision before first contact. Keep two development targets and three new holdouts. The independent evaluator selects the two public holdouts from repository metadata only. Open the three holdouts at the milestone and have the evaluator author their scenarios before sharing diagnostics. Preserve the original role and publish the first results before tuning. Any application used to guide a fix becomes a development target.

Keep application code, prompts, scenario inputs, credentials and transcripts outside this repository. Record source paths and hashes, including local configuration inputs. Check hashes again after execution. Keep a separate record of required files that could not be obtained. Never count a failed reference or an incomplete checkout as runtime parity.

## Running the scorer

Use `python tests/milestone.py PLAN RESULTS OUTPUT` with private JSON paths. The output must be new. See `tests/test_milestone.py` for a minimal schema example. This command scores evidence collected by the operator. It does not execute untrusted projects, verify the provenance of submitted observations or infer coverage from source.

* Freeze a plan with `repos` and `cases`. Inventory each application's agents, tools and handoffs. Include a long conversation, cold process restoration, identical and changed retries, concurrent users, a crash after a committed write and a deployment dry run. Keep model-backed runs separate. A local substitute model cannot verify the configured remote service.
* For each case obtain an uninterrupted reference from the original worker with the real SDK. Record the agent, application state, history, final messages, ordered tool calls with arguments and outputs, and handoffs on every turn. Normalize only documented transport differences such as generated IDs. An opaque object converted to null is insufficient state evidence.
* Exercise the chosen Worker or SDK container with the same inputs. Use a disposable ledger for external writes. Record a verified check only after inspecting its evidence. A successful retry with the latest state does not establish safe recovery from a business write committed before state delivery.
* Submit rows keyed by scenario ID with before and after source hashes and ordered reference and observation pairs. Bind the results to the frozen plan with the scorer's canonical SHA-256 digest. Never overwrite first-contact evidence.

A pass requires equivalent traces. A clear refusal requires explicit rejection with unchanged state and no effects. Successful but different traces count as silent divergences. Build refusals belong in the dry-run report. They do not supply runtime observations. Missing runs, harness errors and unverified effects block completion and stay in the planned denominator. Report pass rates separately by repository, engine and model source. Exit status is nonzero for incomplete coverage or any silent divergence. Review refusals and test provenance before making a release decision.
