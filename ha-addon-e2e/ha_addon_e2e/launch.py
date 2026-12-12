"""Starting a container with teardown registered up front."""

import tempfile
from pathlib import Path

from ha_addon_e2e.container import LAUNCHED, AddonContainer
from ha_addon_e2e.fsutil import remove_tree


def launch(image, network, options, addfinalizer, ports, data_dir=None,
           volume=None, wait=True):
    if options is None:
        raise TypeError(
            "launch() needs the add-on options mapping; the harness cannot know "
            "this add-on's defaults — pass the consumer's default_options()"
        )
    created = []
    if data_dir is None:
        data_dir = Path(tempfile.mkdtemp())
        data_dir.chmod(0o755)
        created.append(data_dir)
    if volume is None:
        volume = Path(tempfile.mkdtemp())
        volume.chmod(0o755)
        created.append(volume)
    started = []

    def cleanup():
        if started:
            started[0].stop()
        for directory in created:
            remove_tree(directory, image=image)

    # Registered before construction: a constructor that fails halfway must
    # still get its temp directories cleaned up.
    addfinalizer(cleanup)
    container = AddonContainer(image, network, data_dir, volume, options, ports)
    started.append(container)
    LAUNCHED.append(container)
    if wait:
        container.wait_ready()
    return container
