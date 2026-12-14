#pragma once

#include <cstddef>
#include <string>

namespace taglib_pybind::file_io {

#ifdef _WIN32
using Path = std::wstring;
#else
using Path = std::string;
#endif

struct Identity {
  unsigned long long dev = 0, ino = 0, size = 0;
  // when it was last written, compared only for equality: seconds and nanoseconds, or Windows's 100 ns ticks
  long long mtime = 0, mtime_frac = 0;
  unsigned int mode = 0;
  long long uid = -1, gid = -1;
  bool is_dir() const { return (mode & 0170000) == 0040000; }
  bool is_regular() const { return (mode & 0170000) == 0100000; }
  bool same_file(const Identity &o) const { return dev == o.dev && ino == o.ino; }
  bool same_content(const Identity &o) const { return size == o.size && mtime == o.mtime && mtime_frac == o.mtime_frac; }
};

int open_read(const Path &path);
bool identity(int fd, Identity &id);
bool path_identity(const Path &path, Identity &id);
bool writable(const Path &path);

long long read_at(int fd, void *buffer, size_t length, long long offset);
bool write_at(int fd, const void *buffer, size_t length, long long offset);
bool truncate_fd(int fd, long long size);
bool sync_fd(int fd);
int close_fd(int fd);

int make_temp(const Path &target, Path &temp);
bool copy_metadata(int fd, const Identity &original);
bool replace(const Path &from, const Path &to);
void remove_file(const Path &path);
void sync_dir(const Path &path);
int copy_file(int src, int dst, unsigned long long size);

}  // namespace taglib_pybind::file_io
