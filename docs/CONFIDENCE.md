# Confidence basis

SmartPlant confidence is an evidence-completeness score, not a probability and not a model calibration claim.

`derive_confidence` returns the minimum quality factor across required measured inputs. Good or fresh inputs contribute `1.0`; partial inputs contribute `0.65`. Missing, stale, unknown, or unmeasured required inputs return an unavailable confidence (`null`). Synthetic fixtures may retain a labelled development value with basis `synthetic_fixture`.
