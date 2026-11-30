Runtime API reference
=====================

These signatures and docstrings are imported from the installed ``plumb``
package during the book build. See :doc:`../explanation/how-plumb-works` for
when to use each operation.

Model
-----

.. autoclass:: plumb.Model
   :members: system, from_graph, by_class, find, find_all, check, resolve, compile, graph, save, validate, export_ontology

Entity
------

.. autoclass:: plumb.core.Entity
   :members: name, type, label, comment, contains, boundary, port, ports, describe_ports, quantity, sensor, actuator, apply_properties, contents, descendants, container, containers, find, find_all, find_parent, find_parents, walk, find_next, find_all_next, find_previous, find_all_previous

Traversal helpers
-----------------

.. autofunction:: plumb.exact

.. autoclass:: plumb.Hop
   :members:

.. autoclass:: plumb.Crossing
   :members:

Connections and snapshots
-------------------------

.. autofunction:: plumb.connect

.. autoclass:: plumb.ConnectionHandle
   :members: identifier, source, target, name, medium, connection_class, label, comment, assign, quantity, sensor, apply_properties

.. autoclass:: plumb.PortHandle
   :members: direction, label, medium, roles, paired_with, pair, maps_to, quantity, sensor, apply_properties

.. autoclass:: plumb.PointRef
   :members: medium, maps_to, quantity, sensor, apply_properties

.. autoclass:: plumb.PointGroupRef
   :members:

.. autoclass:: plumb.ResolvedModel
   :members: source_revision, entities, find, find_all, connection, point, explain, graph

.. autoclass:: plumb.ResolutionReport
   :members: satisfiable, complete

.. autoclass:: plumb.ResolutionExplanation
   :members:

Property schemas and quantities
-------------------------------

.. autoclass:: plumb.PropertySchema
   :members: describe

.. autofunction:: plumb.quantity_field

.. autoclass:: plumb.qudt.QuantityAmount
   :members:

.. autoclass:: plumb.PropertySet
   :members:

Flow sheets
-----------

.. autofunction:: plumb.flowsheet

.. autoclass:: plumb.Flowsheet
   :members: render, save

Class and enum discovery
------------------------

Use ``SomeClass.meta["ChildName"]`` for a descendant scoped to that class.
The lookup also accepts the full Python name or ontology class IRI.

.. autoclass:: plumb.core.ClassMetaView
   :members: iri, label, definition, ontology, registry, canonical, parents, is_a, children, subclasses, descendants, tree, properties, port_contract, describe_ports, abstract

.. autoclass:: plumb.core.Registry
   :members: classes, subclasses, tree, resolve

.. autoclass:: plumb.core.EnumValue
   :members: iri, label, definition, parent, parents, children, descendants, tree, tree_text, is_a, compatible_with

.. autoclass:: plumb.core.PortContract
   :members: describe

.. autoclass:: plumb.core.PortSlot
   :members:

Validation and errors
---------------------

.. autoclass:: plumb.ValidationReport
   :members: violations

.. autoclass:: plumb.core.Issue
   :members:

.. autoexception:: plumb.ModelingError

.. autoexception:: plumb.AmbiguousModelError

.. autoexception:: plumb.UnsatisfiableModelError

.. autoexception:: plumb.ValidationError
