"""Run Hy cells with the IPython machinery used by the DOM tutorial."""

import ast
import inspect
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

import hy
from hy.compiler import hy_compile
from ipykernel.ipkernel import IPythonKernel
from ipykernel.kernelapp import IPKernelApp
from ipykernel.kernelspec import install as install_python_kernel
from ipykernel.zmqshell import ZMQInteractiveShell
from jupyter_client.kernelspec import KernelSpecManager
from traitlets import Type


class HyShell(ZMQInteractiveShell):
    def transform_cell(self, raw_cell):
        """Defer compilation to execution so macro expansion runs once."""
        return f"await get_ipython().run_hy_cell({raw_cell!r})\n"

    async def run_hy_cell(self, source):
        filename = "<jupyter-hy-cell>"
        forms = hy.read_many(source, filename=filename)
        body, expression = hy_compile(
            forms, self.user_module, get_expr=True, filename=filename, source=source
        )
        for tree, mode in ((body, "exec"), (expression, "eval")):
            code = compile(tree, filename, mode, flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
            result = eval(code, self.user_global_ns, self.user_ns)
            if code.co_flags & inspect.CO_COROUTINE:
                result = await result
        return result


class HyKernel(IPythonKernel):
    implementation = "ribosome-hy"
    implementation_version = hy.__version__
    language_info = {
        "name": "hy",
        "version": hy.__version__,
        "mimetype": "text/x-hy",
        "file_extension": ".hy",
        "codemirror_mode": "scheme",
        "pygments_lexer": "hylang",
    }
    shell_class = Type(HyShell, klass=ZMQInteractiveShell)


def install_tutorial_kernels():
    """Register both subkernels in the active Python environment."""
    spec = {
        "argv": [sys.executable, str(Path(__file__).resolve()), "-f", "{connection_file}"],
        "display_name": "Hy (Ribosome)",
        "language": "hy",
    }
    with TemporaryDirectory() as directory:
        (Path(directory) / "kernel.json").write_text(json.dumps(spec), encoding="utf-8")
        KernelSpecManager().install_kernel_spec(
            directory, kernel_name="ribosome-hy", prefix=sys.prefix
        )
    install_python_kernel(
        kernel_name="ribosome-python", display_name="Python (Ribosome)", prefix=sys.prefix
    )


if __name__ == "__main__":
    if sys.argv[1:] == ["--install"]:
        install_tutorial_kernels()
    else:
        IPKernelApp.launch_instance(kernel_class=HyKernel)
