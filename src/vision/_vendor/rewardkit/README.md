# rewardkit worker

`sandbox.py`, `_worker_bootstrap.py` and `_worker_cleanup.py` are taken unmodified from
[harbor-rewardkit](https://github.com/harbor-framework/harbor/tree/main/packages/rewardkit), commit
`88861296dea0a2271f063ccf2fb219b94c2fe284`, and are distributed under the Apache License 2.0 in `LICENSE`.

| File | SHA-256 |
|---|---|
| `sandbox.py` | `a0a928936d8ee6686d170c76784382e283e89e1ee42332cd56f5b7461d517a19` |
| `_worker_bootstrap.py` | `5928b3aa77d540255bb10916d25d851e8c1bc7a703a199f1a013b203a979bdd8` |
| `_worker_cleanup.py` | `62741f6eea824a43444c0a317eebbde2a73c7b6cffdae2135c9ab12a70ee13af` |

`tests/unit/test_vendor.py` fails if any of them changes.
