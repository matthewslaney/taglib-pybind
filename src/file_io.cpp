#include "file_io.h"

#include <algorithm>
#include <cerrno>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <cwchar>
#include <random>
#include <utility>
#include <vector>

#include <fcntl.h>
#include <sys/stat.h>
#ifdef _WIN32
#ifndef NOMINMAX
#define NOMINMAX
#endif
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#include <io.h>
#include <share.h>
#include <windows.h>
#else
#include <unistd.h>
#endif

namespace taglib_pybind::file_io {

namespace {
constexpr size_t COPY_CHUNK = 1 << 20;

bool target_unchanged(const Path &path, const Identity &expected) {
  Identity now;
  if(!path_identity(path, now))
    return false;
  if(!now.same_file(expected) || !now.same_content(expected)) {
    errno = EBUSY;
    return false;
  }
  return true;
}
}  // namespace

Path parent_directory(const Path &path) {
#ifdef _WIN32
  size_t slash = path.find_last_of(L"\\/");
#else
  size_t slash = path.find_last_of('/');
#endif
  return slash == Path::npos ? Path() : path.substr(0, slash + 1);
}

#ifdef _WIN32
int errno_from(DWORD e) {
  switch(e) {
  case ERROR_FILE_NOT_FOUND:
  case ERROR_PATH_NOT_FOUND:
    return ENOENT;
  case ERROR_ACCESS_DENIED:
  case ERROR_SHARING_VIOLATION:
  case ERROR_LOCK_VIOLATION:
    return EACCES;
  case ERROR_FILE_EXISTS:
  case ERROR_ALREADY_EXISTS:
    return EEXIST;
  case ERROR_DISK_FULL:
  case ERROR_HANDLE_DISK_FULL:
    return ENOSPC;
  default:
    return EIO;
  }
}

void fill(const BY_HANDLE_FILE_INFORMATION &info, Identity &id) {
  id.dev = info.dwVolumeSerialNumber;
  id.ino = (static_cast<unsigned long long>(info.nFileIndexHigh) << 32) | info.nFileIndexLow;
  id.size = (static_cast<unsigned long long>(info.nFileSizeHigh) << 32) | info.nFileSizeLow;
  id.mtime = static_cast<long long>((static_cast<unsigned long long>(info.ftLastWriteTime.dwHighDateTime) << 32) |
                                    info.ftLastWriteTime.dwLowDateTime);
  id.mode = (info.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY) ? 0040000 : 0100000;
}

// opened so that the file can still be replaced, renamed or deleted by others while it is open
int open_read(const Path &p) {
  HANDLE h = CreateFileW(p.c_str(), GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE, nullptr,
                         OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, nullptr);
  if(h == INVALID_HANDLE_VALUE) {
    errno = errno_from(GetLastError());
    return -1;
  }
  int fd = _open_osfhandle(reinterpret_cast<intptr_t>(h), _O_RDONLY | _O_BINARY);
  if(fd < 0) {
    CloseHandle(h);
    errno = EMFILE;
  }
  return fd;
}

bool identity(int fd, Identity &id) {
  BY_HANDLE_FILE_INFORMATION info;
  HANDLE h = reinterpret_cast<HANDLE>(_get_osfhandle(fd));
  if(h == INVALID_HANDLE_VALUE || !GetFileInformationByHandle(h, &info)) {
    errno = EIO;
    return false;
  }
  fill(info, id);
  if(GetFileType(h) != FILE_TYPE_DISK)
    id.mode = 0;
  return true;
}

bool path_identity(const Path &p, Identity &id) {
  HANDLE h = CreateFileW(p.c_str(), 0, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE, nullptr, OPEN_EXISTING,
                         FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT, nullptr);
  if(h == INVALID_HANDLE_VALUE) {
    errno = errno_from(GetLastError());
    return false;
  }
  BY_HANDLE_FILE_INFORMATION info;
  bool ok = GetFileInformationByHandle(h, &info) != 0;
  CloseHandle(h);
  if(!ok) {
    errno = EIO;
    return false;
  }
  fill(info, id);
  return true;
}

bool writable(const Path &p) { return _waccess(p.c_str(), 2) == 0; }

long long read_at(int fd, void *buf, size_t n, long long off) {
  if(_lseeki64(fd, off, SEEK_SET) < 0)
    return -1;
  size_t done = 0;
  while(done < n) {
    unsigned int chunk = static_cast<unsigned int>(std::min<size_t>(n - done, 1u << 30));
    int r = _read(fd, static_cast<char *>(buf) + done, chunk);
    if(r < 0)
      return -1;
    if(r == 0)
      break;
    done += static_cast<size_t>(r);
  }
  return static_cast<long long>(done);
}

bool write_at(int fd, const void *buf, size_t n, long long off) {
  if(_lseeki64(fd, off, SEEK_SET) < 0)
    return false;
  size_t done = 0;
  while(done < n) {
    unsigned int chunk = static_cast<unsigned int>(std::min<size_t>(n - done, 1u << 30));
    int r = _write(fd, static_cast<const char *>(buf) + done, chunk);
    if(r < 0)
      return false;
    if(r == 0) {
      errno = ENOSPC;
      return false;
    }
    done += static_cast<size_t>(r);
  }
  return true;
}

bool truncate_fd(int fd, long long length) {
  errno_t e = _chsize_s(fd, length);
  if(e != 0) {
    errno = e;
    return false;
  }
  return true;
}

bool sync_fd(int fd) { return _commit(fd) == 0; }
int close_fd(int fd) { return _close(fd); }

int make_temp(const Path &target, Path &tmp) {
  Path dir = parent_directory(target);
  std::random_device rd;
  for(int i = 0; i < 100; i++) {
    wchar_t suffix[16];
    swprintf(suffix, 16, L"%08x", static_cast<unsigned int>(rd()));
    tmp = dir + L".taglib-pybind-" + suffix + L".tmp";
    int fd = -1;
    errno_t e = _wsopen_s(&fd, tmp.c_str(), _O_RDWR | _O_BINARY | _O_CREAT | _O_EXCL, _SH_DENYNO,
                          _S_IREAD | _S_IWRITE);
    if(e == 0)
      return fd;
    if(e != EEXIST) {
      errno = e;
      return -1;
    }
  }
  errno = EEXIST;
  return -1;
}

bool copy_metadata(int, const Identity &) { return true; }

// SetFileInformationByHandle's FileRenameInfoEx (Windows 10 1709 and later), declared here as older SDK headers leave
// it out
struct RenameInfoEx {
  DWORD flags;
  HANDLE root_directory;
  DWORD file_name_length;
  WCHAR file_name[1];
};
constexpr DWORD RENAME_REPLACE_IF_EXISTS = 0x1, RENAME_POSIX_SEMANTICS = 0x2;
constexpr auto FILE_RENAME_INFO_EX = static_cast<FILE_INFO_BY_HANDLE_CLASS>(22);

// Rename `from` over `to` as POSIX does: `to`'s name is replaced even while other programs have it open (allowing it
// to be deleted, as most do, and as this module does), and they go on reading the old file
bool posix_rename(const Path &from, const Path &to) {
  HANDLE h = CreateFileW(from.c_str(), DELETE | SYNCHRONIZE, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                         nullptr, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, nullptr);
  if(h == INVALID_HANDLE_VALUE)
    return false;
  size_t name_bytes = to.size() * sizeof(WCHAR);
  std::vector<unsigned char> buf(sizeof(RenameInfoEx) + name_bytes);
  auto *info = reinterpret_cast<RenameInfoEx *>(buf.data());
  info->flags = RENAME_REPLACE_IF_EXISTS | RENAME_POSIX_SEMANTICS;
  info->root_directory = nullptr;
  info->file_name_length = static_cast<DWORD>(name_bytes);
  std::memcpy(info->file_name, to.c_str(), name_bytes);
  BOOL ok = SetFileInformationByHandle(h, FILE_RENAME_INFO_EX, info, static_cast<DWORD>(buf.size()));
  CloseHandle(h);
  return ok != 0;
}

static bool replace(const Path &from, const Path &to, const Identity &expected) {
  // Antivirus scanners and the search indexer open new files for a moment; wait for them (up to about a second)
  DWORD e = 0;
  for(int attempt = 0; attempt < 20; attempt++) {
    if(!target_unchanged(to, expected))
      return false;
    // a plain rename where POSIX semantics aren't there (Windows before 10 1709, FAT): it fails while `to` is open
    if(posix_rename(from, to) ||
       MoveFileExW(from.c_str(), to.c_str(), MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH))
      return true;
    e = GetLastError();
    if(e != ERROR_SHARING_VIOLATION && e != ERROR_ACCESS_DENIED && e != ERROR_LOCK_VIOLATION)
      break;
    Sleep(50);
  }
  errno = errno_from(e);
  return false;
}

void remove_file(const Path &p) { _wunlink(p.c_str()); }
int sync_dir(const Path &) { return 0; }

#else  // POSIX

int open_read(const Path &p) {
  int fd;
  do
    fd = ::open(p.c_str(), O_RDONLY | O_CLOEXEC | O_NONBLOCK);
  while(fd < 0 && errno == EINTR);
  return fd;
}

void fill(const struct stat &st, Identity &id) {
  id.dev = static_cast<unsigned long long>(st.st_dev);
  id.ino = static_cast<unsigned long long>(st.st_ino);
  id.size = static_cast<unsigned long long>(st.st_size);
#ifdef __APPLE__
  id.mtime = static_cast<long long>(st.st_mtimespec.tv_sec);
  id.mtime_frac = static_cast<long long>(st.st_mtimespec.tv_nsec);
#else
  id.mtime = static_cast<long long>(st.st_mtim.tv_sec);
  id.mtime_frac = static_cast<long long>(st.st_mtim.tv_nsec);
#endif
  id.mode = static_cast<unsigned int>(st.st_mode);
  id.uid = static_cast<long long>(st.st_uid);
  id.gid = static_cast<long long>(st.st_gid);
}

bool identity(int fd, Identity &id) {
  struct stat st;
  if(fstat(fd, &st) != 0)
    return false;
  fill(st, id);
  return true;
}

bool path_identity(const Path &p, Identity &id) {
  struct stat st;
  if(::lstat(p.c_str(), &st) != 0)
    return false;
  fill(st, id);
  return true;
}

bool writable(const Path &p) { return faccessat(AT_FDCWD, p.c_str(), W_OK, AT_EACCESS) == 0; }

long long read_at(int fd, void *buf, size_t n, long long off) {
  size_t done = 0;
  while(done < n) {
    ssize_t r = pread(fd, static_cast<char *>(buf) + done, n - done, static_cast<off_t>(off + done));
    if(r < 0) {
      if(errno == EINTR)
        continue;
      return -1;
    }
    if(r == 0)
      break;
    done += static_cast<size_t>(r);
  }
  return static_cast<long long>(done);
}

bool write_at(int fd, const void *buf, size_t n, long long off) {
  size_t done = 0;
  while(done < n) {
    ssize_t r = pwrite(fd, static_cast<const char *>(buf) + done, n - done, static_cast<off_t>(off + done));
    if(r < 0) {
      if(errno == EINTR)
        continue;
      return false;
    }
    if(r == 0) {
      errno = ENOSPC;
      return false;
    }
    done += static_cast<size_t>(r);
  }
  return true;
}

bool truncate_fd(int fd, long long length) {
  while(ftruncate(fd, static_cast<off_t>(length)) != 0)
    if(errno != EINTR)
      return false;
  return true;
}

bool sync_fd(int fd) {
#ifdef __APPLE__
  if(fcntl(fd, F_FULLFSYNC) == 0)  // fsync() on macOS leaves the data in the drive's cache
    return true;
#endif
  return fsync(fd) == 0;
}

int close_fd(int fd) { return ::close(fd); }

int make_temp(const Path &target, Path &tmp) {
  tmp = parent_directory(target) + ".taglib-pybind-XXXXXX";
  int fd = mkstemp(tmp.data());
  if(fd >= 0)
    fcntl(fd, F_SETFD, FD_CLOEXEC);
  return fd;
}

// the copy takes the original's permissions, and its owner where this process may set that
bool copy_metadata(int fd, const Identity &orig) {
  if(fchown(fd, static_cast<uid_t>(orig.uid), static_cast<gid_t>(orig.gid)) != 0) {
    // only root can give a file away; the group alone may still be settable
    if(fchown(fd, static_cast<uid_t>(-1), static_cast<gid_t>(orig.gid)) != 0) {
    }
  }
  if(fchmod(fd, static_cast<mode_t>(orig.mode & 07777)) == 0)
    return true;
  // A file system without Unix permissions (FAT, exFAT, some SMB and FUSE mounts) may refuse to change them, which
  // it can't store anyway. This process owns the copy, so elsewhere these errors don't happen.
  return errno == EPERM || errno == ENOTSUP || errno == EOPNOTSUPP || errno == ENOSYS || errno == EINVAL;
}

static bool replace(const Path &from, const Path &to, const Identity &expected) {
  return target_unchanged(to, expected) && ::rename(from.c_str(), to.c_str()) == 0;
}
void remove_file(const Path &p) { ::unlink(p.c_str()); }

int sync_dir(const Path &dir) {
  Descriptor fd(::open(dir.empty() ? "." : dir.c_str(), O_RDONLY | O_CLOEXEC));
  if(fd.get() < 0)
    return errno;
  while(fsync(fd.get()) != 0) {
    if(errno == EINVAL || errno == ENOTSUP || errno == EOPNOTSUPP)
      return 0;  // this filesystem does not support syncing directories
    if(errno != EINTR)
      return errno;
  }
  return 0;
}
#endif

// copy `size` bytes of `src` to `dst`; 0 or an errno value
int copy_file(int src, int dst, unsigned long long size) {
  std::vector<char> buf(COPY_CHUNK);
  unsigned long long done = 0;
  while(done < size) {
    size_t n = static_cast<size_t>(std::min<unsigned long long>(COPY_CHUNK, size - done));
    long long r = read_at(src, buf.data(), n, static_cast<long long>(done));
    if(r < 0)
      return errno ? errno : EIO;
    if(static_cast<size_t>(r) != n)
      return EIO;  // the file got shorter while it was being copied
    if(!write_at(dst, buf.data(), n, static_cast<long long>(done)))
      return errno ? errno : EIO;
    done += n;
  }
  return 0;
}

int Descriptor::release() { return std::exchange(fd_, -1); }

int Descriptor::close() { return fd_ < 0 ? 0 : close_fd(release()); }

TemporaryFile::TemporaryFile(const Path &target) : fd_(make_temp(target, path_)), pending_(fd_.get() >= 0) {}

TemporaryFile::~TemporaryFile() {
  if(pending_) {
    fd_.close();
    remove_file(path_);
  }
}

bool TemporaryFile::commit(const Path &target, const Identity &expected) {
  if(!replace(path_, target, expected))
    return false;
  pending_ = false;
  return true;
}

}  // namespace taglib_pybind::file_io
