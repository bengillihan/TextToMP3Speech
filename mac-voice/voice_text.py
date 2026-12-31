"""Text preparation and audio helpers for the Mac voice service.

Copied from the owner's text_to_mp3.py (numbers and Bible references as words,
sentence splitting, silence trimming, loudness). Kept unchanged so the service
reads text exactly as the standalone script does. Heavy libraries (numpy,
num2words) are imported lazily inside the functions that need them.
"""
import re

MAX_WORDS = 40               # longest piece the voice reads well in one go
GAP = {"cut": 0.12, "sentence": 0.35, "paragraph": 0.80}   # seconds of quiet between pieces
KBPS = 128

# ---------- the text: numbers and Bible references as words ----------
BOOKS = {
    "Genesis": "Gen", "Exodus": "Exod Ex", "Leviticus": "Lev", "Numbers": "Num", "Deuteronomy": "Deut Dt",
    "Joshua": "Josh", "Judges": "Judg", "Ruth": "", "Samuel": "Sam", "Kings": "Kgs", "Chronicles": "Chron Chr",
    "Ezra": "", "Nehemiah": "Neh", "Esther": "Esth", "Job": "", "Psalm": "Ps Psa", "Psalms": "Pss",
    "Proverbs": "Prov", "Ecclesiastes": "Eccl Eccles", "Song of Solomon": "", "Song of Songs": "", "Isaiah": "Isa",
    "Jeremiah": "Jer", "Lamentations": "Lam", "Ezekiel": "Ezek", "Daniel": "Dan", "Hosea": "Hos", "Joel": "",
    "Amos": "", "Obadiah": "Obad", "Jonah": "", "Micah": "Mic", "Nahum": "Nah", "Habakkuk": "Hab",
    "Zephaniah": "Zeph", "Haggai": "Hag", "Zechariah": "Zech", "Malachi": "Mal", "Matthew": "Matt Mt", "Mark": "Mk",
    "Luke": "Lk", "John": "Jn", "Acts": "", "Romans": "Rom", "Corinthians": "Cor", "Galatians": "Gal",
    "Ephesians": "Eph", "Philippians": "Phil", "Colossians": "Col", "Thessalonians": "Thess", "Timothy": "Tim",
    "Titus": "", "Philemon": "Philem", "Hebrews": "Heb", "James": "Jas", "Peter": "Pet", "Jude": "", "Revelation": "Rev",
}
NUMBERED = {"Samuel", "Kings", "Chronicles", "Corinthians", "Thessalonians", "Timothy", "Peter", "John"}
MAYBE_NAMES = {"Sam", "Tim", "Dan", "Phil", "Col", "Pet", "Gal", "Mic", "Ex", "Rev"}
BOOK_NAMES = {name: name for name in BOOKS}
for _name, _short in BOOKS.items():
    for _s in _short.split():
        BOOK_NAMES[_s] = _name
_BOOK = "|".join(sorted((re.escape(b) for b in BOOK_NAMES), key=len, reverse=True))
_NTH = {"1": "First", "2": "Second", "3": "Third", "I": "First", "II": "Second", "III": "Third"}


def words(n, to="cardinal"):
    from num2words import num2words
    return num2words(n, to=to).replace(" and ", " ").replace(",", "")


def verse(chapter, first, last=None, last_chapter=None):
    """'9', '35', '41' -> 'nine, verses thirty-five to forty-one'"""
    if last_chapter:
        return "%s to %s" % (verse(chapter, first), verse(last_chapter, last))
    if last:
        return "%s, verses %s to %s" % (words(int(chapter)), words(int(first)), words(int(last)))
    if int(first) == 0:
        return words(int(chapter)) + " o'clock"
    if first[0] == "0":
        return "%s oh %s" % (words(int(chapter)), words(int(first)))
    if int(first) < 10 or int(first) > 99 or int(chapter) > 99:
        return "%s, verse %s" % (words(int(chapter)), words(int(first)))
    return "%s %s" % (words(int(chapter)), words(int(first)))


def year(n):
    if n % 1000 == 0 or 2000 < n < 2010 or n < 1000:
        return words(n)
    high, low = divmod(n, 100)
    return words(high) + (" hundred" if low == 0 else " oh " + words(low) if low < 10 else " " + words(low))


def speakable(text):
    """The page as it should be said out loud, with no digits left in it."""
    t = text.replace("\r\n", "\n").replace("\r", "\n").replace("\u00a0", " ").replace("\u2011", "-")
    t = re.sub(r"[\u200b\ufeff\u00ad]", "", t)
    # leftover formatting from a chat or a web page
    t = re.sub(r"(?m)^\s{0,3}#{1,6}\s+", "", t)
    t = re.sub(r"(?m)^\s*(?:[-*\u2022]|\d{1,2}[.)])\s+", "", t)
    t = re.sub(r"(?m)^\s*(?:-{3,}|\*{3,}|_{3,})\s*$", "", t)
    t = re.sub(r"\[([^\]]+)\]\(https?://[^)\s]+\)", r"\1", t)
    t = re.sub(r"\*\*|__|`|(?<!\w)[*_](?=\w)|(?<=[\w.,!?])[*_](?!\w)", "", t)
    t = t.replace("\u2013", "-").replace("\u2212", "-").replace("&", " and ")
    t = re.sub(r"\s*(?:\u2014|--+| - )\s*", " \u2014 ", t)
    t = re.sub(r"\bLORD\b", "Lord", t)

    # Bible references: "1 Cor. 13:4-7", "John 9:35\u201310:6", "Ps. 23", "v. 3"
    def ref(m):
        nth, book = m.group("nth"), BOOK_NAMES[m.group("book")]
        if nth and book not in NUMBERED:
            return m.group(0)
        short, dotted = m.group("book") != book, m.group("dot")
        if not m.group("ch") and (short or nth in ("I", "II", "III")):
            return m.group(0)                          # "Rev. Jones", "I John saw it"
        if m.group("book") in MAYBE_NAMES and not (nth or dotted or m.group("v1")):
            return m.group(0)                          # "Sam 4 years later"
        name = (_NTH[nth] + " " if nth else "") + book
        if m.group("v1"):
            return name + " " + verse(m.group("ch"), m.group("v1"), m.group("v2"), m.group("ch2"))
        if m.group("ch"):
            to = " to " + words(int(m.group("chto"))) if m.group("chto") else ""
            return name + " " + words(int(m.group("ch"))) + to
        return name
    t = re.sub(r"\b(?:(?P<nth>[123]|I{1,3})\s+)?(?P<book>" + _BOOK + r")\b(?P<dot>\.(?=\s*\d))?"
               r"(?:\s+(?P<ch>\d{1,3})(?::(?P<v1>\d{1,3})[a-c]?(?:-(?:(?P<ch2>\d{1,3}):)?(?P<v2>\d{1,3})[a-c]?)?"
               r"|-(?P<chto>\d{1,3})(?!\d|:))?(?![\d,]*\d))?", ref, t)
    t = re.sub(r"\b[Vv]v\.\s*(?=\d)", "verses ", t)
    t = re.sub(r"\b[Vv]\.\s*(?=\d)", "verse ", t)
    t = re.sub(r"\b[Cc]h(?:ap)?\.\s*(?=\d)", "chapter ", t)

    # short forms whose full stop would otherwise end the sentence
    for short, long in (("Dr", "Doctor"), ("Mr", "Mister"), ("Mrs", "Missus"), ("St", "Saint"), ("Rev", "Reverend"),
                        ("vs", "versus"), ("cf", "compare"), ("etc", "et cetera"), ("No", "number"), ("ca?", "about")):
        end = r"(?=\s*\d)" if short in ("No", "ca?") else r"(?=[\s,;)])"
        t = re.sub(r"\b%s\.%s" % (short, end), long, t)
    t = re.sub(r"\be\.g\.,?", "for example,", t)
    t = re.sub(r"\bi\.e\.,?", "that is,", t)
    stop = r"(?:\.(?!\s+[\"'\u201c\u2018(]*[A-Z0-9$]|\s*$))?"         # drop the dot unless it also ends the sentence
    t = re.sub(r"(?<=\d)\s*B\.?\s?C\.?\s?E\b" + stop, " B C E", t)
    t = re.sub(r"(?<=\d)\s*B\.?\s?C\b" + stop, " B C", t)
    t = re.sub(r"(?<=\d)\s*A\.?\s?D\b" + stop, " A D", t)
    t = re.sub(r"(?<!\d )\bA\.?\s?D\.?\s*(?=\d)", "A D ", t)
    t = re.sub(r"(\d)-(?=\d+ (?:B C|A D)\b)", r"\1 to ", t)
    t = re.sub(r"\b(1\d\d\d)(?=(?: to \d+)? (?:B C|A D)\b)", lambda m: year(int(m.group(1))), t)
    # "In 586 B.C. Jerusalem fell": that dot doesn't end the sentence
    t = re.sub(r"(?m)((?:^|[.!?]\S?\s+)(?:In|By|Around|About|Before|After|Since)\s[^.!?,\n]{0,30} (?:B C|A D))\.(?=\s+[A-Z])", r"\1,", t)

    # dates such as 6/15/2027
    months = "January February March April May June July August September October November December".split()
    t = re.sub(r"\b(1[0-2]|0?[1-9])/(3[01]|[12]\d|0?[1-9])/((?:19|20)\d\d)\b", lambda m: "%s %s, %s" % (
        months[int(m.group(1)) - 1], words(int(m.group(2)), "ordinal"), year(int(m.group(3)))), t)

    # clock times, then bare verses such as "9:35-41"
    def clock(m):
        h, mm = int(m.group(1)), int(m.group(2) or 0)
        said = words(h) + ("" if mm == 0 else " oh " + words(mm) if mm < 10 else " " + words(mm))
        return said + " " + m.group(3)[0].upper() + "M"
    t = re.sub(r"\b(\d{1,2})(?::(\d\d))?\s*([AaPp])\.?[Mm]\b" + stop, clock, t)
    t = re.sub(r"\b(\d{1,3}):(\d{1,3})[a-c]?(?:-(?:(\d{1,3}):)?(\d{1,3}))?\b",
               lambda m: verse(m.group(1), m.group(2), m.group(4), m.group(3)), t)

    # money, percent, ordinals, decades, years, everything else
    def money(m):
        whole, cents, size = int(m.group(1).replace(",", "")), m.group(2), m.group(3)
        if size:
            return words(float("%d.%s" % (whole, cents)) if cents else whole) + " " + size + " dollars"
        said = words(whole) + (" dollar" if whole == 1 else " dollars")
        return said + (" and " + words(int(cents)) + " cents" if cents and int(cents) else "")
    t = re.sub(r"\$\s?(\d[\d,]*)(?:\.(\d{1,2}))?(?:\s+(hundred|thousand|million|billion|trillion))?\b", money, t)
    t = re.sub(r"(?<=\d)\s?%", " percent", t)
    t = re.sub(r"\b(\d+)(?:st|nd|rd|th)\b", lambda m: words(int(m.group(1)), "ordinal"), t)
    t = re.sub(r"#\s?(?=\d)", "number ", t)
    t = re.sub(r"\b(1[1-9]|20)(\d)0s\b", lambda m: _decade(int(m.group(1)), int(m.group(2)) * 10), t)
    for frac, said in (("1/2", "one half"), ("1/3", "one third"), ("2/3", "two thirds"), ("1/4", "one quarter"),
                       ("3/4", "three quarters")):
        t = re.sub(r"(?<![\d/])%s(?![\d/])" % frac, said, t)
    t = re.sub(r"(?<=\d)-(?=\d)", " to ", t)
    t = re.sub(r"(?<=\d)/(?=\d)", " ", t)
    t = re.sub(r"(?<![\d,.])(1[1-9]\d\d|20\d\d)(?!\d|,\d|\.\d)(?!\s+(?:people|men|women|years|miles|feet|pages|talents|percent|soldiers))",
               lambda m: year(int(m.group(1))), t)
    t = re.sub(r"\b(\d{1,3}(?:,\d{3})+|\d+)(\.\d+)?(?=([A-Za-z])?)", lambda m: words(
        float(m.group(1).replace(",", "") + m.group(2)) if m.group(2) else int(m.group(1).replace(",", "")))
        + (" " if m.group(3) else ""), t)
    t = re.sub(r"(?<=[A-Za-z])(\d+)", lambda m: " " + words(int(m.group(1))), t)        # MP3, A1
    t = re.sub(r"[ \t]+", " ", t)
    return re.sub(r" +([,.;:!?])", r"\1", t).strip()


def _decade(high, low):
    names = {0: "hundreds", 10: "tens", 20: "twenties", 30: "thirties", 40: "forties", 50: "fifties", 60: "sixties",
             70: "seventies", 80: "eighties", 90: "nineties"}
    return "two thousands" if high == 20 and low == 0 else words(high) + " " + names[low]


# ---------- splitting ----------
def word_count(s):
    return len(re.findall(r"[a-zA-Z]+", s))


def split_pieces(text, limit):
    """[(piece, what follows it)], whole sentences where they fit, else cut at a comma, else between words."""
    out = []
    for para in re.split(r"\n+", text):
        para = " ".join(para.split())
        if not re.search(r"[A-Za-z]", para):
            continue
        if para[-1].isalnum():
            para += "."
        units = []                      # (text, ends a sentence)
        for sent in sentences(para):
            if word_count(sent) <= limit:
                units.append((sent, True))
                continue
            parts = []
            for clause in re.split(r"(?<=[,;:\u2014])\s+", sent):
                while word_count(clause) > limit:       # no comma to cut at: cut between words
                    ws, n = clause.split(" "), 0
                    while n < len(ws) and word_count(" ".join(ws[:n + 1])) <= limit:
                        n += 1
                    n = max(n, 1)
                    parts.append(" ".join(ws[:n]))
                    clause = " ".join(ws[n:])
                if parts and word_count(parts[-1] + " " + clause) <= limit:
                    parts[-1] += " " + clause
                elif clause:
                    parts.append(clause)
            units += [(p, i == len(parts) - 1) for i, p in enumerate(parts)]
        cur, ended = "", True
        for unit, ends in units:
            if cur and ended and word_count(cur + " " + unit) <= limit:
                cur, ended = cur + " " + unit, ends
            else:
                if cur:
                    out.append((cur, "sentence" if ended else "cut"))
                cur, ended = unit, ends
        if cur:
            out.append((cur, "paragraph"))
    return out


def sentences(para):
    """Cut after . ! or ? and any closing quote, when the next word starts with a capital."""
    at = [0] + [m.end() for m in re.finditer(r"[.!?][\"'\u201d\u2019)\]]*\s+(?=[\"'\u201c\u2018(\[]*[A-Z])", para)]
    return [para[a:b].strip() for a, b in zip(at, at[1:] + [len(para)]) if para[a:b].strip()]


# ---------- sound ----------
def trim(audio, rate):
    """Cut the quiet off both ends, keeping 40 ms."""
    import numpy as np
    step = max(1, rate // 100)
    n = len(audio) // step
    if n < 5:
        return audio
    level = np.sqrt((audio[:n * step].reshape(n, step) ** 2).mean(axis=1))
    loud = np.nonzero(level > max(level.max() * 0.01, 1e-4))[0]
    if not len(loud):
        return audio[:0]
    return audio[max(0, (loud[0] - 4) * step):(loud[-1] + 5) * step]


def same_loudness(audio, rate, target_db=-20.0):
    """Bring speech to one level, so every MP3 plays equally loud."""
    import numpy as np
    step = rate // 20
    n = len(audio) // step
    level = np.sqrt((audio[:n * step].reshape(n, step) ** 2).mean(axis=1))
    speech = level[level > level.max() * 0.05]
    gain = 10 ** (target_db / 20) / max(float(np.sqrt((speech ** 2).mean())), 1e-6)
    x = audio * gain
    over = np.abs(x) > 0.7                     # round off the few peaks above -3 dB
    x[over] = np.sign(x[over]) * (0.7 + 0.25 * np.tanh((np.abs(x[over]) - 0.7) / 0.25))
    return x




def encode_mp3(audio, rate):
    """Mono MP3 at KBPS, as bytes. Same settings for every response so the
    app can join pieces with ffmpeg -c copy."""
    import lameenc, numpy as np
    enc = lameenc.Encoder()
    enc.set_bit_rate(KBPS); enc.set_in_sample_rate(rate); enc.set_channels(1); enc.set_quality(2)
    pcm = (np.clip(audio, -1, 1) * 32767).astype("<i2").tobytes()
    return bytes(enc.encode(pcm)) + bytes(enc.flush())
