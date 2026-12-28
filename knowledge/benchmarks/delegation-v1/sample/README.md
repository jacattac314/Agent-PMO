# Delegation · synthetic comparison

Each worker pair receives the same eight cases per heartbeat. The difference counts additional correct decisions. A minus sign means the edit performed worse.

| Heartbeat | Original | Edited | Difference |
| --- | ---: | ---: | ---: |
| 1 | 18/24 | 20/24 | +2 |
| 2 | 16/24 | 21/24 | +5 |
| 3 | 19/24 | 19/24 | 0 |
| **All** | 53/72 | 60/72 | +7 |

## Worker instructions

| Worker | Original | Edited | Difference | Lower scores on heartbeat |
| --- | ---: | ---: | ---: | --- |
| Scout | 17/24 | 19/24 | +2 | None |
| Forge | 18/24 | 21/24 | +3 | 3 |
| Atlas | 18/24 | 20/24 | +2 | 1 |

- **Scout** · Missed 2 positive cases. Delegation changed the minimum from [3](original/Scout.md) to [2](edited/Scout.md).
- **Forge** · Accepted 2 negative cases. Delegation changed the minimum from [2](original/Forge.md) to [3](edited/Forge.md).
- **Atlas** · Missed 2 positive cases. Delegation changed the minimum from [3](original/Atlas.md) to [2](edited/Atlas.md).

## What to remember

Inspect each role separately. A higher combined score can hide a worse result for one worker. Keep all originals until fresh, independently judged cases support an update.

[Full case records and calibration observations](index.json) · [Method](../README.md)
