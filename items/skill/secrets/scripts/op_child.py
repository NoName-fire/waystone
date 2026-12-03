"""Entry point for op run after it resolves the selected environment variable."""
import os
import subprocess
import sys


def main(variable, args):
    value = os.environ.get(variable)
    if not value or value.startswith("op://") or len(os.fsencode(value)) > 32 * 1024:
        return 1
    if not args:
        return 0
    marker_hex, *command = args
    marker = bytes.fromhex(marker_hex)
    environment = {k: v for k, v in os.environ.items() if not k.startswith("OP_")}
    sys.stderr.buffer.write(marker)
    sys.stderr.buffer.flush()
    try:
        result = subprocess.call(command, env=environment)
        return result if result >= 0 else 128 - result
    except FileNotFoundError:
        print("secret-run: command not found", file=sys.stderr)
        return 127
    except OSError:
        print("secret-run: cannot execute command", file=sys.stderr)
        return 126
    finally:
        sys.stderr.buffer.write(marker)
        sys.stderr.buffer.flush()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2:]))
