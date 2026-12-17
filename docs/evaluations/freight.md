# Freight migration evaluation

17 December 2026. Groq hosted openai/gpt-oss-120b. This is one synthetic Python application, not a general success rate.

[Live job JSON](freight-report.json) | [Unmodified model diff](freight.patch) | [Fixture](../../tests/agent_case.py) | [Independent checks](../../tests/test_agent_verify.py)

## What happened

The fixture replayed a field moving from mass_kg to a nested amount and unit. A separate archive client uses the same route. Only the new dispatch service changed. The original failed the new response. A rename alone failed, and failing to convert grams produced 2750 in place of 2.75. The legacy model-only dry run left one finding unresolved. That dry run did not generate a repair.

The first live agent attempt stopped on a provider error after three actions. After retry and diagnostic changes, the second live attempt finished in 383.81 seconds with 23 recorded actions. The controller rejected four plans containing test paths. The agent edited freight/model.py and freight/mapper.py, failed a test, inspected more code, revised the mapper and passed the test. The archived service, tests and original checkout remained unchanged.

The verifier reproduced the failure and checked one visible test and three independently supplied tests covering the old shape, mixed gram and kilogram rows, and empty output. The independent suite failed on the original and passed on the candidate. A fresh scan reported no breaking findings or warnings. Applying the resulting patch to a disposable copy changed exactly the two reported files. The agent did not commit or publish anything.

## Review before adoption

The patch assumes unrecognized units are kilograms. It changes the Parcel dataclass constructor and replaces the mass_kg attribute, which can affect callers outside this fixture. The independent suite did not check these cases. Reject unsupported units or agree an explicit conversion policy and validate public callers before production use.

The model prompt and protected-path feedback were tightened after the successful run. The archived patch predates that change. No further live requests were made. No token billing estimate or production reliability claim is available.
