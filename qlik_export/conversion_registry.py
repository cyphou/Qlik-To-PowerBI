"""Initial, deliberately non-exhaustive Qlik conversion-risk registry.

Categories describe the *potential* conversion of detected syntax, not the
outcome of a conversion. No entry establishes semantic equivalence.
"""

from dataclasses import dataclass
from typing import Tuple


@dataclass(frozen=True)
class ConversionRule:
    feature: str
    category: str
    target_hint: str
    assumptions: Tuple[str, ...]
    remediation: str


RULES = {
    "set_analysis": ConversionRule(
        "set_analysis", "approximated", "CALCULATE and filter arguments",
        ("Selection state, set operators and filter context may differ.",
         "The converter does not necessarily handle every set expression."),
        "Inspect the generated DAX and compare results against Qlik selections.",
    ),
    "aggr": ConversionRule(
        "aggr", "approximated", "DAX iterators or SUMMARIZE/ADDCOLUMNS",
        ("Grouping, multiplicity, ordering and evaluation context require review.",
         "A detected call is not proof that conversion succeeded."),
        "Inspect the generated DAX and compare grouped results with Qlik.",
    ),
    "skew": ConversionRule(
        "skew", "unsupported", "No equivalent established",
        ("The converter contains a neutral-value fallback, not a skewness calculation.",),
        "Replace the fallback with a validated implementation and compare values.",
    ),
    "hash128": ConversionRule(
        "hash128", "unsupported", "No equivalent established",
        ("A text-formatting fallback is not the Qlik hash.",),
        "Implement and validate compatible hash semantics before relying on keys.",
    ),
    "hash160": ConversionRule(
        "hash160", "unsupported", "No equivalent established",
        ("A text-formatting fallback is not the Qlik hash.",),
        "Implement and validate compatible hash semantics before relying on keys.",
    ),
    "hash256": ConversionRule(
        "hash256", "unsupported", "No equivalent established",
        ("A text-formatting fallback is not the Qlik hash.",),
        "Implement and validate compatible hash semantics before relying on keys.",
    ),
    "evaluate": ConversionRule(
        "evaluate", "unsupported", "No dynamic evaluation equivalent established",
        ("Converter behavior depends on its Evaluate policy; it is not observed here.",),
        "Review the chosen policy and replace dynamic evaluation with validated logic.",
    ),
}

for _feature in ("above", "below", "peek", "previous", "rangesum"):
    RULES[_feature] = ConversionRule(
        _feature, "approximated", "Ordering-dependent DAX or Power Query logic",
        ("Row order, partitioning and load versus chart context may differ.",
         "A detected call is not proof of conversion or equivalent results."),
        "Review the generated logic and compare ordered results with Qlik.",
    )

RULES["qvd"] = ConversionRule(
    "qvd", "approximated", "Pre-converted data or a compatible connector",
    ("A QVD source requires an available conversion or compatible connector.",
     "Detection does not establish that the generated source can be refreshed."),
    "Verify the actual source, refresh configuration and data against Qlik.",
)