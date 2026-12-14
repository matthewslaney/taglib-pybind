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

Path parent_directory(const Path &path);
int sync_dir(const Path &directory);

class Descriptor {
public:
  explicit Descriptor(int fd) : fd_(fd) {}
  ~Descriptor() { close(); }
  Descriptor(const Descriptor &) = delete;
  Descriptor &operator=(const Descriptor &) = delete;
  int get() const { return fd_; }
  int release();
  int close();
  void reset(int fd);

private:
  int fd_;
};

class SaveLock {
public:
  SaveLock() = default;
  ~SaveLock();
  SaveLock(const SaveLock &) = delete;
  SaveLock &operator=(const SaveLock &) = delete;
  int acquire(const Path &path, const Identity &expected);

private:
#ifdef _WIN32
  void *mutex_ = nullptr;
#else
  Descriptor file_{-1};
#endif
};

class TemporaryFile {
public:
  explicit TemporaryFile(const Path &target);
  ~TemporaryFile();
  int fd() const { return fd_.get(); }
  const Path &path() const { return path_; }
  int copy_from(const Path &source, int source_fd, const Identity &original);
  bool preserve_metadata(int source_fd, const Identity &original) const;
  int close() { return fd_.close(); }
  bool commit(const Path &target, const Identity &expected);

private:
  Path path_;
  Descriptor fd_;
  bool pending_;
};

}  // namespace taglib_pybind::file_io
