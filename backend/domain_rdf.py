"""Project typed objects into the existing business graph without mutating the packaged schema."""
from rdflib import BNode, Graph, Literal, OWL, RDF, RDFS, SH, XSD
from rdflib.collection import Collection

import ontology

DATATYPES = {"number": XSD.decimal, "integer": XSD.integer, "text": XSD.string,
             "date": XSD.date, "boolean": XSD.boolean}


def schema(kb, domain):
    if not domain.types:
        return None
    model = Graph().parse(ontology.MODEL, format="turtle")
    classes = {k: ontology.resource("Type", kb, k) for k in domain.types}
    shapes = {k: BNode() for k in classes}

    def field(start, name, target, *, spec=None, steps=None):
        prop = ontology.resource("Property", kb, start, name)
        ref = target in classes.values()
        model.add((prop, RDF.type, OWL.ObjectProperty if ref else OWL.DatatypeProperty))
        model.add((prop, RDFS.label, Literal(name)))
        model.add((prop, RDFS.domain, classes[start]))
        model.add((prop, RDFS.range, target))
        if steps:
            head = BNode()
            model.add((prop, OWL.propertyChainAxiom, head))
            Collection(model, head, steps)
        # BusinessEntity is a closed shape. Permit this property there, constrain it on its subtype.
        allowed, constraint = BNode(), BNode()
        model.add((ontology.KB.BusinessEntityShape, SH.property, allowed))
        model.add((allowed, SH.path, prop))
        model.add((shapes[start], SH.property, constraint))
        model.add((constraint, SH.path, prop))
        model.add((constraint, SH["class"] if ref else SH.datatype, target))
        model.add((constraint, SH.maxCount, Literal(1)))
        if spec and spec.required:
            model.add((constraint, SH.minCount, Literal(1)))
        if spec and spec.choices:
            head = BNode()
            model.add((constraint, SH["in"], head))
            Collection(model, head, [Literal(choice, datatype=XSD.string) for choice in spec.choices])

    for name, kind in classes.items():
        model.add((kind, RDF.type, OWL.Class))
        model.add((kind, RDFS.subClassOf, ontology.KB.BusinessEntity))
        model.add((kind, RDFS.label, Literal(name)))
        model.add((shapes[name], RDF.type, SH.NodeShape))
        model.add((shapes[name], SH.targetClass, kind))
        for key, spec in domain.types[name].items():
            target = classes[spec.to] if spec.to else DATATYPES[spec.kind]
            field(name, key, target, spec=spec)
    for name, chain in domain.paths.items():
        start, props = chain.start, []
        for step in chain.steps:
            props.append(ontology.resource("Property", kb, start, step))
            start = domain.types[start][step].to
        field(chain.start, name, classes[start], steps=props)
    return model


def project(graph, entity, kb, domain):
    for name, obj in domain.objects.items():
        subject = entity(name)
        graph.add((subject, RDF.type, ontology.resource("Type", kb, obj.type)))
        for key, value in obj.values.items():
            spec = domain.types[obj.type][key]
            target = entity(value) if spec.to else Literal(value, datatype=DATATYPES[spec.kind])
            graph.add((subject, ontology.resource("Property", kb, obj.type, key), target))
