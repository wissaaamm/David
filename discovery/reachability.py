"""Bounded argument tracing for automatic screening. Only suppress the specific weak probe."""
import re

from discovery import leads


NAME = r"[A-Za-z_]\w*"
ASSIGN = re.compile(r"^\s*(?:(?:const|let|var|final|int|double|long)\s+)?(" + NAME +
                    r")\s*(?::=|=(?!=|>))\s*(.+?)\s*;?\s*$")
INTEGER = re.compile(r"(?:(?:Math\.)?(?:max|min)\(\s*\d+\s*,\s*)?(?:Math\.(?:floor|ceil|round|trunc)|"
                     r"int|round|math\.(?:Floor|Ceil|Round))\([^()]+\)\)?$")
ROUND = re.compile(r"\b(?:Math\.(?:floor|ceil|round|trunc)|int|round|math\.(?:Floor|Ceil|Round))"
                   r"\(\s*(" + NAME + r")\s*\)")
EMPTY_EXIT = re.compile(r"^\s*if\s*\(?\s*(?:(?:not\s+|!)(\w+)|"
                        r"(?:len\((\w+)\)|(\w+)\.(?:length|size\(\)))\s*===?\s*0)"
                        r"\s*\)?\s*[:{]?\s*(?:return|throw|raise|continue)\b")
GUARD = re.compile(r"^\s*if\s*\(?\s*(?:typeof\s+)?(" + NAME + r")"
                   r"(?:\.length)?\s*(?:!==?|===?|[<>]=?|is(?: not)?\b)\s*[^;{}]*?"
                   r"\s*\)?\s*[:{]?\s*(?:return|throw|raise|continue)\b")


def trace(code, start, pos, symbol, original=None):
    """Follow simple local bindings backwards. Stop at writes, ambiguous aliases and function boundaries."""
    hit = re.search(r"\b" + re.escape(symbol) + r"\s*\((.*)", code[pos])
    if not hit:
        return []
    args = hit[1].split(")", 1)[0]
    names = set(re.findall(r"\b" + NAME + r"\b", args))
    if len(names) > 12:
        return []
    facts = []
    for name in sorted(names):
        if not re.search(r"(?:^|[,{])\s*" + re.escape(name) + r"\s*(?:[,}]|$)", args):
            continue
        current = name
        bindings = []
        for i in range(pos-1, max(start, pos-256), -1):
            line = code[i]
            if current not in line:
                continue
            guard = EMPTY_EXIT.match(line) or GUARD.match(line)
            if guard and current in guard.groups():
                raw = original[i] if original else line
                if (len(line)-len(line.lstrip()) == len(code[pos])-len(code[pos].lstrip())
                        and not leads.SECURITY_ISSUE.search(raw)):
                    bindings.append(dict(line=i+1, code=raw.strip()[:190]))
                    constraint = "nonempty" if guard.re is EMPTY_EXIT else "early exit"
                    facts.append(dict(argument=name, constraint=constraint, bindings=bindings))
                    break
            assignment = ASSIGN.fullmatch(line)
            if assignment and assignment[1] == current:
                value = assignment[2].strip()
                if len(value) > 160 or leads.SECURITY_ISSUE.search(line):
                    break
                bindings.append(dict(line=i+1, code=line.strip()[:190]))
                if re.fullmatch(NAME, value) and len(bindings) < 3:
                    current = value
                    continue
                if INTEGER.fullmatch(value) and value.count("(") == value.count(")"):
                    facts.append(dict(argument=name, constraint="integer", bindings=bindings))
                elif re.fullmatch(r"-?\d{1,9}|true|false|True|False", value):
                    facts.append(dict(argument=name, constraint="constant", bindings=bindings))
                elif re.search(r"\b(?:Math\.)?(?:min|max|clamp)\(|\?\?|\|\||\bor\b|"
                               r"\.(?:strip|trim|lower|toLowerCase)\(|\?\s*[^:]+:", value):
                    raw = original[i] if original else line
                    if not leads.SECURITY_ISSUE.search(raw):
                        bindings[-1]["code"] = raw.strip()[:190]
                        facts.append(dict(argument=name, constraint="computed input", bindings=bindings))
                break
            if re.search(r"\b" + re.escape(current) + r"\b\s*(?:[+\-*/%&|^]?=(?!=)|\+\+|--)", line):
                break
        if len(facts) == 2:
            break
    return facts


def exclusion(row, sites):
    """Do not generalize a sampled caller's constraints to all public uses."""
    match = row.get("match") or {}
    if row["number"] or match.get("prediction") or not sites:
        return ""
    if any(site.get("partial") for site in sites):
        return ""
    if match.get("length_guard") and not match.get("contract") and not match.get("test_gap"):
        # Only prune the empty-input probe of a private unary helper. A singleton
        # check can still fail when the caller rules out empty collections.
        symbol = re.escape(row["symbol"])
        decl = re.search(r"\bdef\s+" + symbol + r"\((\w+)\)\s*:", row["excerpt"])
        if (row["symbol"].startswith("_") and decl and
                re.search(r"\blen\(" + re.escape(decl[1]) + r"\)\s*==\s*0\b", row["evidence"].split("|")[0])):
            def guarded(site):
                invocation = re.search(r"\b" + symbol + r"\((\w+)\)", site["call"])
                return invocation and any(f["constraint"] == "nonempty" and f["argument"] == invocation[1]
                                          for f in site.get("inputs", []))
            if all(guarded(site) for site in sites):
                return "Observed callers discard empty input before this private helper"
    if not match.get("requirement"):
        return ""
    # Discard a speculative fractional discrepancy only when all observed callers
    # already round the same option and the contract doesn't promise fractional inputs.
    if re.search(r"\b(?:fractional|float|decimal|subsecond)\b", match["contract"]["text"], re.I):
        return ""
    for param in ROUND.findall(row["excerpt"]):
        if not re.search(r"\b(?:shorter|longer|less|greater|below|above|before|after)\b",
                         match["contract"]["text"], re.I):
            continue
        if not re.search(r"\b" + re.escape(param) + r"\b", match["contract"]["text"]):
            continue
        if all(any(f["argument"] == param and f["constraint"] == "integer" for f in s.get("inputs", []))
               for s in sites):
            return f"Observed callers already round {param} to an integer"
    return ""
