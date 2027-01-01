"""Whether Command.update does what the model in specs/command-update does, step by step. See its README."""

import pytest

from update_walk import Graph, graph, walk


@pytest.mark.parametrize('name', graph.SMALLER)
@pytest.mark.asyncio
async def test_the_library_does_what_the_model_does(name):
    model = Graph(name)
    assert await walk(model) == sum(map(len, model.steps))


@pytest.mark.asyncio
async def test_a_subcommand_does_the_same_if_a_class_replaces_its_group():
    model = Graph('Cogs')
    assert await walk(model, replaced=True) == sum(map(len, model.steps))


@pytest.mark.parametrize('name', graph.SMALLER)
def test_graphs_are_from_this_model(name):
    """If this fails then the model was changed, but its graphs were not made again. See graph.py."""
    assert Graph(name).source == graph.source(name)
