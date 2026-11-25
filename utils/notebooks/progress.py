"""Progress reporting for notebook calls into a running kernel."""

from inspect import signature

from tqdm.auto import tqdm


async def run_with_progress(operation, *args, progress, **kwargs):
    """Use the operation's progress bar when its loaded version supports one."""
    if 'progress' in signature(operation).parameters:
        return await operation(*args, progress=progress, **kwargs)
    with tqdm(total=1, desc=progress, unit='stage') as bar:
        result = await operation(*args, **kwargs)
        bar.update()
        return result
