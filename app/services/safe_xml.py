"""Parse untrusted XML uploads: no DTD, no entities, bounded size and shape.

Uses the stdlib expat parser with defusedxml's strictest policy (forbid_dtd) applied by
hand, so no dependency is added. A DTD is how entity expansion ("billion laughs") and
external entities (XXE) arrive; it is refused when expat reaches `<!DOCTYPE`, BEFORE the
internal subset is read, so no entity is ever declared. A schema-defined format such
as Green Button (ESPI) has no reason to carry one.

The byte cap bounds the input; it does not bound the tree. 20 MB of `<a/>` is five
million elements and ~860 MB of memory, and 20 MB of nested `<a>` is worse, so element
count and nesting depth are capped too.
"""
from xml.etree.ElementTree import TreeBuilder
from xml.parsers import expat

# A real export spends 20+ bytes per element, so 20 MB of genuine data stays under this.
MAX_ELEMENTS = 1_000_000
MAX_DEPTH = 32              # ESPI nests 7 deep (feed/entry/content/.../timePeriod/start)


class XMLRefused(ValueError):
    """The document is refused unread; the message says why."""


class _Stop(Exception):
    pass


def parse(raw: bytes):
    """The root Element of `raw`, or XMLRefused."""
    parser = expat.ParserCreate(namespace_separator="}")
    builder, count, depth = TreeBuilder(), [0], [0]

    def refuse(what):
        def handler(*_args):
            raise _Stop(f"the file declares {what}. A Green Button file needs none, and a "
                        f"DTD is how entity-expansion and external-entity attacks are "
                        f"delivered, so the file is refused unread.")
        return handler

    parser.StartDoctypeDeclHandler = refuse("a DTD (<!DOCTYPE>)")
    parser.EntityDeclHandler = refuse("an entity declaration")
    parser.UnparsedEntityDeclHandler = refuse("an unparsed entity declaration")
    parser.ExternalEntityRefHandler = refuse("an external entity reference")
    parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)

    def qname(name):
        return "{" + name if "}" in name else name

    def start(name, attrs):
        count[0] += 1
        depth[0] += 1
        if count[0] > MAX_ELEMENTS:
            raise _Stop(f"the file holds more than {MAX_ELEMENTS:,} elements; no genuine "
                        "export of this size does, so it is refused unread")
        if depth[0] > MAX_DEPTH:
            raise _Stop(f"the file nests elements more than {MAX_DEPTH} deep; no genuine "
                        "export does, so it is refused unread")
        builder.start(qname(name), {qname(k): v for k, v in attrs.items()})

    def end(name):
        depth[0] -= 1
        builder.end(qname(name))

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = builder.data
    parser.buffer_text = True
    try:
        parser.Parse(raw, True)
    except _Stop as exc:
        raise XMLRefused(str(exc))
    except expat.ExpatError as exc:
        raise XMLRefused(f"the file is not well-formed XML: {exc}")
    return builder.close()
