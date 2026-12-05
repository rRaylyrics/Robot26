#!/usr/bin/env python3
"""Mechanical cross-check for narrations (no second model involved).

A narration may only claim a finger pair opened or closed if the recorded joint
state shows it moving. Two grades of evidence come out of the state series:

  * the gripper stayed OPEN the whole window - it provably cannot have taken hold of
    anything, so a grasp claim about that arm is a mechanical false positive;
  * the gripper stayed CLOSED - that is ambiguous (it may already have been holding
    something when the window began), so it is reported as context only, never as a
    fault.

This is deliberately narrow: it under-reports rather than over-reports, because a
wrong accusation is worse than a missed one.
"""
import re

GRIP_VERBS = ("夹住", "夹起", "抓起", "拿起", "提起", "夹紧", "夹取", "抓住", "握住",
              "松开", "放下", "放置", "放到", "滑落", "掉落", "脱手", "夹持")
# 否定/存疑标记：句子里出现这些词不算「断言抓取」——机械反证要抓的是
# 「明明没动却写动了」，不是说对了却被罚。
NEGATIONS = ("没有", "未", "无", "看不清", "看不出", "不确定", "不明确",
             "而非", "不是", "并未", "疑似")
# monitor_frames.state_transitions() 的两种"没变化"措辞：只有全程张开是强否决。
STAYED_OPEN = "%s夹爪本段没有开合变化（一直保持张开"
STAYED_CLOSED = "%s夹爪本段没有开合变化（一直保持闭合"


def claims(text, arm_words):
    """Sentences that mention one of arm_words and positively assert a grip."""
    hits = []
    for sentence in re.split(r"[。；\n]", str(text or "")):
        sentence = sentence.strip()
        if not sentence or any(n in sentence for n in NEGATIONS):
            continue
        if any(v in sentence for v in GRIP_VERBS) and any(w in sentence for w in arm_words):
            hits.append(sentence[:120])
    return hits


def _arms(transitions_text, template):
    out = []
    for arm, label in (("left", "左臂"), ("right", "右臂")):
        if (template % label) in str(transitions_text or ""):
            out.append((arm, label))
    return out


def score(text, transitions_text):
    """{"left": [sentences]} for arms whose gripper stayed OPEN (hard denial)."""
    out = {}
    for arm, label in _arms(transitions_text, STAYED_OPEN):
        words = (label, label + "的", "左夹爪" if arm == "left" else "右夹爪")
        found = claims(text, words)
        if found:
            out[arm] = found
    return out


def context(text, transitions_text):
    """Arms whose gripper stayed CLOSED: ambiguous, reported but never a fault."""
    return {arm: claims(text, (label, label + "的",
                               "左夹爪" if arm == "left" else "右夹爪"))
            for arm, label in _arms(transitions_text, STAYED_CLOSED)}


def count(text, transitions_text):
    """Sentences asserting a grip by an arm whose gripper provably stayed open."""
    return sum(len(v) for v in score(text, transitions_text).values())


def summarize(text, transitions_text):
    hits = score(text, transitions_text)
    if not hits:
        return "无强否决级别的抓取断言"
    parts = []
    for arm, sentences in hits.items():
        label = "左臂" if arm == "left" else "右臂"
        parts.append("%s夹爪全程张开却有 %d 句抓取断言" % (label, len(sentences)))
    return "；".join(parts)
