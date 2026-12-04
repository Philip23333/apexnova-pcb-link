#!/usr/bin/env python3
"""Generate two WildSeed plots and package them for the existing Gazebo world."""

import argparse
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import xml.etree.ElementTree as ET

from wildseed.core.forest import WorldPopulator


PLOTS = (
    {'name': 'plantation', 'asset': 'island_tree_02', 'center': (52, 39), 'seed': 271,
     'size': 81, 'landmark_scale': 5.0,
     'planting': {'row_distance': 8.1, 'plant_distance': 8.1,
                  'angle': 0, 'jitter': 0, 'missing': 0,
                  'yaw': 'random', 'scale_range': (1.05, 1.28)}},
    {'name': 'dense', 'asset': 'tree_small_02', 'center': (-52, 39), 'seed': 272,
     'size': 82, 'landmark_scale': 3.75,
     'scatter': {'count': 132, 'min_distance': 3.2, 'scale_range': (1.25, 1.7)}},
)


def flat_terrain(path, half):
    triangles = (
        ((-half, -half), (half, -half), (half, half)),
        ((-half, -half), (half, half), (-half, half)),
    )
    lines = ['solid flat']
    for triangle in triangles:
        lines.extend(('facet normal 0 0 1', 'outer loop'))
        lines.extend(f'vertex {x} {y} 0' for x, y in triangle)
        lines.extend(('endloop', 'endfacet'))
    path.parent.mkdir(parents=True)
    path.write_text('\n'.join([*lines, 'endsolid flat', '']))


def plot_instances(path, asset, plot):
    model = path / 'models/tree' / asset.name
    model.parent.mkdir(parents=True)
    model.symlink_to(asset.resolve(), target_is_directory=True)
    flat_terrain(path / 'models/ground/mesh/terrain.stl', plot['size'] / 2 + 4)
    (path / 'worlds').mkdir()
    generator = WorldPopulator(path, seed=plot['seed'])
    density = dict.fromkeys(('tree', 'rock', 'bush', 'grass', 'sand'), 0)
    if 'planting' in plot:
        rows = {'tree': {'field_size': plot['size'], **plot['planting']}}
    else:
        scatter = plot['scatter']
        density['tree'] = scatter['count']
        generator.MIN_DISTANCES = {**generator.MIN_DISTANCES, 'tree': scatter['min_distance']}
        generator.CROSS_CATEGORY_DISTANCES = {
            **generator.CROSS_CATEGORY_DISTANCES, ('tree', 'tree'): scatter['min_distance'],
        }
        generator.SCALE_RANGES = {**generator.SCALE_RANGES, 'tree': scatter['scale_range']}
        rows = None
    world = generator.create_forest_world(density, rows_config=rows)
    instances = json.loads(world.with_suffix('.instances.json').read_text())['instances']
    # Replace the nearest tree in place so the plot keeps its count and segmentation labels.
    landmark = min(instances, key=lambda tree: tree['pose']['x'] ** 2 + tree['pose']['y'] ** 2)
    landmark['pose'].update(x=0, y=0, z=0, roll=0, pitch=0)
    landmark['scale'] = plot['landmark_scale']
    return instances


def tree_model(asset, mesh_dir, instance, label):
    model = ET.parse(asset / 'model.sdf').getroot().find('model')
    model.set('name', instance['name'])
    pose = instance['pose']
    ET.SubElement(model, 'pose').text = ' '.join(str(pose[k]) for k in ('x', 'y', 'z', 'roll', 'pitch', 'yaw'))
    for mesh in model.findall('.//mesh'):
        uri = mesh.find('uri')
        source = asset / uri.text
        dest = mesh_dir / source.name
        if not dest.exists():
            shutil.copyfile(source, dest)
        uri.text = 'model://wildseed/' + dest.name
        ET.SubElement(mesh, 'scale').text = ' '.join([str(instance['scale'])] * 3)
    plugin = ET.SubElement(model, 'plugin', filename='gz-sim-label-system', name='gz::sim::systems::Label')
    ET.SubElement(plugin, 'label').text = str(label)
    return model


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('wildseed_models', type=Path)
    parser.add_argument('fleet_output', type=Path)
    args = parser.parse_args()
    mesh_dir = args.fleet_output / 'models/wildseed'
    mesh_dir.mkdir(parents=True, exist_ok=True)
    output = args.fleet_output / 'wildseed'
    output.mkdir(parents=True, exist_ok=True)
    root = ET.Element('sdf', version='1.9')
    world = ET.SubElement(root, 'world', name='wildseed_forest')
    instances = []
    with TemporaryDirectory() as scratch:
        for plot in PLOTS:
            asset = args.wildseed_models / 'tree' / plot['asset']
            for instance in plot_instances(Path(scratch) / plot['name'], asset, plot):
                instance['name'] = f"wildseed_{plot['name']}_{instance['name']}"
                for axis, offset in zip(('x', 'y'), plot['center']):
                    instance['pose'][axis] = round(instance['pose'][axis] + offset, 4)
                label = len(instances) + 1
                if label >= 255:
                    raise ValueError('Gazebo tree labels require fewer than 255 trees')
                world.append(tree_model(asset, mesh_dir, instance, label))
                instances.append({**instance, 'label': label, 'plot': plot['name']})
    ET.indent(root, space='  ')
    ET.ElementTree(root).write(output / 'forest.sdf', encoding='unicode')
    (output / 'instances.json').write_text(json.dumps({
        'plots': PLOTS, 'count': len(instances), 'instances': instances,
    }, indent=2) + '\n')
    print(f'Saved {len(instances)} labeled trees to {output}')


if __name__ == '__main__':
    main()
