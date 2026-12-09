# Live Verification Results (20261203T120151Z)

- Provider: `groq` | Max throttle wait: `60.0s`

## E2E Trials (3x)
| Trial | Exit Code | Duration (s) |
|---|---|---|
| 1 | 1 | 66.39 |
| 2 | 1 | 18.11 |
| 3 | 1 | 12.09 |

## HEAD Benchmark JSON
```json
{
  "mode": "live",
  "context_cache": {
    "cold_ms": 1.303,
    "warm_ms": 0.248
  },
  "cross_file": {
    "n": 5,
    "median_ms": 20909.03,
    "p95_ms": 28557.4,
    "per_node_median_ms": {
      "context": 1.84,
      "detect": 2682.46,
      "review": 5.75,
      "security": 1302.68,
      "generate_tests": 4197.24,
      "sandbox": 2960.33,
      "analyze_results": 1.46
    }
  },
  "standalone_file": {
    "n": 5,
    "median_ms": 8472.1,
    "p95_ms": 10433.77,
    "per_node_median_ms": {
      "context": 1.38,
      "detect": 629.69,
      "review": 644.33,
      "security": 1239.87,
      "generate_tests": 3317.31,
      "sandbox": 2542.97,
      "analyze_results": 1.09
    }
  },
  "repo_reanalysis": {
    "cold_ms": 166.66,
    "warm_ms": 113.6,
    "cold_cached_count": 0,
    "warm_cached_count": 5
  }
}
```

## Baseline Benchmark JSON
```json
{
  "mode": "live",
  "context_cache": {
    "cold_ms": 1.299,
    "warm_ms": 0.317
  },
  "cross_file": {
    "n": 5,
    "median_ms": 22627.69,
    "p95_ms": 25217.95,
    "per_node_median_ms": {
      "context": 1.59,
      "detect": 2638.88,
      "review": 3.61,
      "security": 1337.38,
      "generate_tests": 4868.54,
      "sandbox": 2665.57,
      "analyze_results": 1.42
    }
  },
  "standalone_file": {
    "n": 5,
    "median_ms": 9789.79,
    "p95_ms": 12898.77,
    "per_node_median_ms": {
      "context": 1.57,
      "detect": 1295.17,
      "review": 1345.08,
      "security": 1270.72,
      "generate_tests": 3370.49,
      "analyze_results": 1.33,
      "sandbox": 2609.25
    }
  },
  "repo_reanalysis": {
    "cold_ms": 182.18,
    "warm_ms": 104.0,
    "cold_cached_count": 0,
    "warm_cached_count": 5
  }
}
```