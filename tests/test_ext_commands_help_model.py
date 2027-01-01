"""Whether the help command does what the models in specs/help-command do, step by step. See the README there."""

import pytest

from help_walk import SPEC, Graph, graph, walk, walk_registration

REGISTRATION = [name for name, constants in graph.GRAPHS.items() if 'NameOf' in constants]
USES = [name for name in graph.GRAPHS if name not in REGISTRATION]
USES += [name for name in graph.BIG if (SPEC / 'graphs' / f'{name}.graph').exists()]


@pytest.mark.parametrize('name', USES)
@pytest.mark.asyncio
async def test_uses_do_what_the_model_does(name):
    assert await walk(name) == sum(map(len, Graph(name).steps))


@pytest.mark.parametrize('name', REGISTRATION)
def test_assignments_do_what_the_model_does(name):
    assert walk_registration(name) == sum(map(len, Graph(name).steps))


@pytest.mark.parametrize('name', REGISTRATION + USES)
def test_graphs_are_from_this_model(name):
    """If this fails then the model was changed, but its graphs were not made again. See graph.py."""
    assert Graph(name).source == graph.source(name)
