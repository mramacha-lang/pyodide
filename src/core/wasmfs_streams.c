#include <emscripten.h>
#include <errno.h>
#include <stdbool.h>
#include <stddef.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/stat.h>
#include <termios.h>

// clang-format off
EM_JS(int, wasmfs_terminal_size, (int fd, struct winsize* size), {
  const dimensions = Module.API.wasmfsTerminalSize?.(fd);
  if (!dimensions) {
    return 0;
  }
  if (size) {
    const index = size >>> 1;
    Module.HEAPU16[index] = dimensions[0];
    Module.HEAPU16[index + 1] = dimensions[1];
    Module.HEAPU16[index + 2] = 0;
    Module.HEAPU16[index + 3] = 0;
  }
  return 1;
});
// clang-format on

// The Wasm syscall ABI lowers the C variadic ioctl argument to a pointer.
int
__real___syscall_ioctl(int fd, int request, void* args);

static bool
is_pyodide_stream(int fd)
{
  const char* const paths[] = {
    "/dev/pyodide-stdin",
    "/dev/pyodide-stdout",
    "/dev/pyodide-stderr",
  };
  struct stat actual;
  struct stat original;
  return fd >= 0 && fd < 3 && fstat(fd, &actual) == 0 &&
         stat(paths[fd], &original) == 0 && actual.st_dev == original.st_dev &&
         actual.st_ino == original.st_ino;
}

int
__wrap___syscall_ioctl(int fd, int request, void* args)
{
  switch (request) {
    case TIOCGWINSZ:
    case TCGETS:
    case TCSETS:
    case TCSETSW:
    case TCSETSF:
      if (is_pyodide_stream(fd) && wasmfs_terminal_size(fd, NULL)) {
        if (!args || !*(void**)args) {
          return -EFAULT;
        }
        if (request == TIOCGWINSZ) {
          wasmfs_terminal_size(fd, *(struct winsize**)args);
        }
        if (request == TCGETS) {
          struct termios* state = *(struct termios**)args;
          memset(state, 0, sizeof(*state));
          state->c_iflag = ICRNL | IXON;
          state->c_oflag = OPOST | ONLCR;
          state->c_cflag = CS8 | CREAD;
          state->c_lflag = ECHO | ICANON | ISIG;
          state->c_cc[VMIN] = 1;
        }
        return 0;
      }
      break;
  }
  return __real___syscall_ioctl(fd, request, args);
}

int
__real_isatty(int fd);

int
__wrap_isatty(int fd)
{
  if (!is_pyodide_stream(fd)) {
    return __real_isatty(fd);
  }
  if (wasmfs_terminal_size(fd, NULL)) {
    return 1;
  }
  errno = ENOTTY;
  return 0;
}
