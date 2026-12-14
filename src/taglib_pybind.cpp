// taglib_pybind: a Python binding to TagLib's tags as they are stored. ID3v2 frames, MP4 items and Vorbis comments
// are read and written as such, without TagLib's format-neutral property names, so the caller decides which field
// goes where. Frames are added as their ID3v2.4 bytes, which TagLib parses into its own frame classes, so a tag saved
// as ID3v2.3 still has its text encodings and date frames converted by TagLib.
//
// ID3v2 frames the caller doesn't change, and frames the caller adds, are written back with the field bytes they
// were read or added with, as other tag editors do: TagLib renders every frame again from what it parsed, which
// changes some other apps' frames (Traktor keeps binary data in TXXX frames; a genre starting with "(" reads as ID3v1
// numbers). It also keeps the frames ID3v2.4 retired (TSIZ, RVAD, EQUA, TRDA) in a tag saved as ID3v2.3, which TagLib
// drops. TagLib writes every frame header with no flags set, so a frame's grouping byte is dropped (its fields are
// kept), and a tag holding an encrypted or compressed frame, which TagLib can't write back, isn't saved.
//
// Vorbis comments (FLAC, Ogg Vorbis, Opus) are read and written here, byte for byte: TagLib's own XiphComment
// upper-cases every field name and ends a value at its first zero byte, which would change other apps' fields
// (Serato pads its Ogg cue data with zero bytes) whenever a file is saved. An Ogg file's comment packet goes through
// TagLib's Ogg layer; a FLAC file's comment block is written here, which leaves the file's other metadata blocks and
// any ID3 tag as they were. A WAV file's ID3v2 chunk is written here too, as TagLib's WAV save rewrites its iXML and
// bext chunks.
//
// A save never writes the file in place. The file is copied next to itself, TagLib (or the code here) writes the
// copy through a stream that checks every read and write, the copy is flushed to disk, and only then is it renamed
// over the original. A failed write raises OSError and leaves the original as it was. A save also refuses to write a
// file that was replaced or changed since it was opened, so a second File open on the same path can't write over
// the first one's save from its stale picture of the file.
#include <pybind11/pybind11.h>
#include <pybind11/stl.h>

#include <algorithm>
#include <array>
#include <cctype>
#include <cerrno>
#include <climits>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <cwchar>
#include <map>
#include <memory>
#include <mutex>
#include <random>
#include <set>
#include <stdexcept>
#include <string>
#include <utility>
#include <vector>

#include <attachedpictureframe.h>
#include <commentsframe.h>
#include <flacfile.h>
#include <flacproperties.h>
#include <generalencapsulatedobjectframe.h>
#include <id3v1genres.h>
#include <id3v1tag.h>
#include <id3v2frame.h>
#include <id3v2framefactory.h>
#include <id3v2header.h>
#include <id3v2synchdata.h>
#include <id3v2tag.h>
#include <mp4atom.h>
#include <mp4coverart.h>
#include <mp4file.h>
#include <mp4itemfactory.h>
#include <mp4stem.h>
#include <mp4tag.h>
#include <mpegfile.h>
#include <oggfile.h>
#include <oggpageheader.h>
#include <opusfile.h>
#include <ownershipframe.h>
#include <synchronizedlyricsframe.h>
#include <taglib.h>
#include <textidentificationframe.h>
#include <tiostream.h>
#include <uniquefileidentifierframe.h>
#include <unknownframe.h>
#include <unsynchronizedlyricsframe.h>
#include <urllinkframe.h>
#include <vorbisfile.h>
#include <wavfile.h>

// after TagLib's headers, so that none of windows.h's macros can reach them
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

namespace py = pybind11;
using namespace TagLib;

namespace {

constexpr std::array<const char *, 4> RETIRED_IN_V24 = {"TSIZ", "RVAD", "EQUA", "TRDA"};  // TIME and TDAT merge into TDRC
constexpr std::array<const char *, 4> DOWNGRADE_TEXT_FRAMES = {"TDOR", "TDRC", "TIPL", "TMCL"};
constexpr unsigned int MAX_ID3V2_SIZE = (1u << 28) - 1;      // 28-bit synchsafe integer max (a frame's or a tag's size)
constexpr unsigned int MAX_FLAC_BLOCK_SIZE = (1u << 24) - 1;  // a FLAC metadata block's 24-bit length
constexpr unsigned int FLAC_NEW_PADDING = 4096;
constexpr size_t COPY_CHUNK = 1 << 20;

template <size_t N>
bool matches_id(const ByteVector &id, const std::array<const char *, N> &ids) {
  return std::any_of(ids.begin(), ids.end(), [&](const char *candidate) { return id == ByteVector(candidate, 4); });
}

// ID3v2.4 bytes for a frame: its ID, synchsafe size, zero flags, then its fields
ByteVector frame_bytes(const ByteVector &frame_id, const ByteVector &fields) {
  return frame_id + ID3v2::SynchData::fromUInt(fields.size()) + ByteVector(2, '\0') + fields;
}

// True when `frame` carries a leading ID3v2 text-encoding byte that uses an ID3v2.4-only encoding (UTF-16BE or UTF-8)
bool has_v24_only_encoding(const ID3v2::Frame *frame, const ByteVector &fields) {
  if(fields.isEmpty())
    return false;
  unsigned char enc = static_cast<unsigned char>(fields[0]);
  if(enc != 2 && enc != 3)
    return false;
  return dynamic_cast<const ID3v2::TextIdentificationFrame *>(frame) != nullptr ||
         dynamic_cast<const ID3v2::CommentsFrame *>(frame) != nullptr ||
         dynamic_cast<const ID3v2::UnsynchronizedLyricsFrame *>(frame) != nullptr ||
         dynamic_cast<const ID3v2::SynchronizedLyricsFrame *>(frame) != nullptr ||
         dynamic_cast<const ID3v2::UserUrlLinkFrame *>(frame) != nullptr ||
         dynamic_cast<const ID3v2::GeneralEncapsulatedObjectFrame *>(frame) != nullptr ||
         dynamic_cast<const ID3v2::AttachedPictureFrame *>(frame) != nullptr ||
         dynamic_cast<const ID3v2::OwnershipFrame *>(frame) != nullptr;
}

struct Error : std::runtime_error {
  using std::runtime_error::runtime_error;
};

// ---------- the operating system's files, with every error reported ----------
namespace sys {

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
                         FILE_FLAG_BACKUP_SEMANTICS, nullptr);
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
  size_t slash = target.find_last_of(L"\\/");
  Path dir = slash == Path::npos ? Path() : target.substr(0, slash + 1);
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

bool replace(const Path &from, const Path &to) {
  // Antivirus scanners and the search indexer open new files for a moment; wait for them (up to about a second)
  DWORD e = 0;
  for(int attempt = 0; attempt < 20; attempt++) {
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
void sync_dir(const Path &) {}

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
  if(::stat(p.c_str(), &st) != 0)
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

std::string dir_of(const Path &target) {
  size_t slash = target.find_last_of('/');
  return slash == Path::npos ? std::string() : target.substr(0, slash + 1);
}

int make_temp(const Path &target, Path &tmp) {
  std::string tmpl = dir_of(target) + ".taglib-pybind-XXXXXX";
  std::vector<char> buf(tmpl.begin(), tmpl.end());
  buf.push_back('\0');
  int fd = mkstemp(buf.data());
  if(fd >= 0) {
    fcntl(fd, F_SETFD, FD_CLOEXEC);
    tmp = buf.data();
  }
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

bool replace(const Path &from, const Path &to) { return ::rename(from.c_str(), to.c_str()) == 0; }
void remove_file(const Path &p) { ::unlink(p.c_str()); }

void sync_dir(const Path &target) {
  std::string dir = dir_of(target);
  int fd = ::open(dir.empty() ? "." : dir.c_str(), O_RDONLY | O_CLOEXEC);
  if(fd >= 0) {
    fsync(fd);
    ::close(fd);
  }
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

}  // namespace sys

// TagLib's I/O, over a file descriptor, noting the first failed read or write (TagLib's own FileStream ignores them).
// It reads the original file and never writes it: a save redirects it to a copy, which is the only file it writes.
class CheckedStream : public IOStream {
public:
  CheckedStream(int fd, const sys::Path &name) : original_(fd), fd_(fd), name_(name) {}
  ~CheckedStream() override { close_original(); }

  int original_fd() const { return original_; }
  void close_original() {
    if(original_ >= 0)
      sys::close_fd(original_);
    if(fd_ == original_)
      fd_ = -1;
    original_ = -1;
  }
  // from now on read and write `fd` (a copy of the original, which the caller owns)
  void redirect(int fd) {
    fd_ = fd;
    writable_ = true;
    pos_ = 0;
  }
  int error() const { return error_; }
  void set_read_limit(offset_t limit) { read_limit_ = limit; }

  FileName name() const override { return name_.c_str(); }

  ByteVector readBlock(size_t length) override {
    if(fd_ < 0 || length == 0)
      return ByteVector();
    long long len = this->length();
    if(pos_ >= len)
      return ByteVector();
    // a length read from a damaged file can be anything: read no more than the file holds
    unsigned long long n = std::min<unsigned long long>(length, static_cast<unsigned long long>(len - pos_));
    n = std::min<unsigned long long>(n, UINT_MAX);
    ByteVector buffer(static_cast<unsigned int>(n));
    long long got = sys::read_at(fd_, buffer.data(), static_cast<size_t>(n), pos_);
    if(got < 0) {
      fail(errno);
      return ByteVector();
    }
    buffer.resize(static_cast<unsigned int>(got));
    pos_ += got;
    return buffer;
  }

  void writeBlock(const ByteVector &data) override {
    if(!can_write())
      return;
    if(!sys::write_at(fd_, data.data(), data.size(), pos_)) {
      fail(errno);
      return;
    }
    pos_ += data.size();
  }

  void insert(const ByteVector &data, offset_t start = 0, size_t replace = 0) override {
    if(!can_write())
      return;
    long long len = length();
    if(error_)
      return;
    if(start < 0) {
      fail(EINVAL);
      return;
    }
    if(start <= len) {
      auto replaced =
          static_cast<long long>(std::min<unsigned long long>(replace, static_cast<unsigned long long>(len - start)));
      long long tail = start + replaced;
      long long delta = static_cast<long long>(data.size()) - replaced;
      if(delta > 0) {
        // move what follows towards the end, last chunk first so nothing is overwritten before it is moved
        for(long long end = len; end > tail && !error_;) {
          long long n = std::min<long long>(COPY_CHUNK, end - tail);
          move(end - n, end - n + delta, n);
          end -= n;
        }
      } else if(delta < 0) {
        for(long long from = tail; from < len && !error_;) {
          long long n = std::min<long long>(COPY_CHUNK, len - from);
          move(from, from + delta, n);
          from += n;
        }
        if(!error_ && !sys::truncate_fd(fd_, len + delta))
          fail(errno);
      }
    }
    if(error_)
      return;
    pos_ = start;
    writeBlock(data);
  }

  void removeBlock(offset_t start = 0, size_t length = 0) override { insert(ByteVector(), start, length); }

  bool readOnly() const override { return !writable_; }
  bool isOpen() const override { return fd_ >= 0; }

  void seek(offset_t offset, Position p = Beginning) override {
    long long base = p == Beginning ? 0 : p == Current ? pos_ : length();
    // an offset read from a damaged file can be anything
    if(offset > 0 ? base <= LLONG_MAX - offset : base + offset >= 0)
      pos_ = base + offset;
  }

  offset_t tell() const override { return pos_; }

  offset_t length() override {
    sys::Identity id;
    if(fd_ < 0)
      return 0;
    if(!sys::identity(fd_, id)) {
      fail(errno);
      return 0;
    }
    auto size = static_cast<offset_t>(id.size);
    return read_limit_ < 0 ? size : std::min(size, read_limit_);
  }

  void truncate(offset_t length) override {
    if(can_write() && !sys::truncate_fd(fd_, length))
      fail(errno);
  }

private:
  bool can_write() {
    if(error_)
      return false;
    if(!writable_ || fd_ < 0) {
      fail(EBADF);  // never the original
      return false;
    }
    return true;
  }
  void fail(int e) {
    if(!error_)
      error_ = e ? e : EIO;
  }
  void move(long long from, long long to, long long n) {
    std::vector<char> buf(static_cast<size_t>(n));
    long long got = sys::read_at(fd_, buf.data(), buf.size(), from);
    if(got != n) {
      fail(got < 0 ? errno : EIO);
      return;
    }
    if(!sys::write_at(fd_, buf.data(), buf.size(), to))
      fail(errno);
  }

  int original_;
  int fd_;
  sys::Path name_;
  bool writable_ = false;
  long long pos_ = 0;
  offset_t read_limit_ = -1;
  int error_ = 0;
};

// Serializes a File's methods across threads. A thread that has to wait does so without the GIL, so a save that
// released the GIL can take it back and finish.
class Guard {
public:
  explicit Guard(std::mutex &m) : lock_(m, std::try_to_lock) {
    if(!lock_.owns_lock()) {
      py::gil_scoped_release release;
      lock_.lock();
    }
  }

private:
  std::unique_lock<std::mutex> lock_;
};

struct OriginalFrame {
  ByteVector fields;
  unsigned int version;
};

struct Comment {
  ByteVector key;
  ByteVector value;
  bool has_equals = true;
};

// TagLib's frame factory, noting the frames it would write back differently from how they were read
class KeepingFactory : public ID3v2::FrameFactory {
public:
  using ID3v2::FrameFactory::createFrame;
  mutable std::map<const ID3v2::Frame *, OriginalFrame> originals;

  ID3v2::Frame *createFrame(const ByteVector &frame_data, ID3v2::Frame::Header *header,
                            const ID3v2::Header *tagHeader) const override {
    unsigned int version = tagHeader->majorVersion();
    const unsigned int stored_size = header->frameSize();  // the tag's parser steps on by the size as stored
    ByteVector data = frame_data;
    if(version >= 3 && header->groupingIdentity() && !header->encryption())
      header = without_group_byte(data, header, version);

    ByteVector frame_id = header->frameID();
    unsigned int size = header->frameSize();
    unsigned int header_size = header->size();
    // frames TagLib renamed from ID3v2.2 and 2.3 IDs are converted back by TagLib itself; encoded frames are left
    // to TagLib, and frames stored with size 0 are discarded and deleted by ID3v2::Tag::parse() (never record a
    // pointer to them). A grouped frame with no fields but its group byte is kept as empty: not written back.
    bool renamed = version < 3 || (version == 3 && (frame_id == "TDRC" || frame_id == "TDOR" || frame_id == "TIPL"));
    bool to_taglib = renamed || header->compression() || header->encryption() || header->unsynchronisation() ||
                     header->dataLengthIndicator() || tagHeader->unsynchronisation() || stored_size == 0 ||
                     header_size > data.size() || size > data.size() - header_size;
    ID3v2::Frame *frame = ID3v2::FrameFactory::createFrame(data, header, tagHeader);
    if(!to_taglib) {
      ByteVector fields = data.mid(header_size, size);
      if(frame->render().mid(frame->headerSize()) != fields)
        originals[frame] = {fields, version};
    }
    frame->header()->setFrameSize(stored_size);  // render() sets it to the rendered size
    return frame;
  }

private:
  // TagLib 2.3 reads a grouped frame's group byte as one of its fields. Remove the byte and the flag from `data` and
  // return a header to match (taking `header`). The frame is written back without them anyway: TagLib writes frames
  // without flags.
  static ID3v2::Frame::Header *without_group_byte(ByteVector &data, ID3v2::Frame::Header *header,
                                                  unsigned int version) {
    // the byte comes first in ID3v2.4 (4.1.2), after a compressed frame's decompressed size in ID3v2.3 (3.3.1)
    unsigned int header_size = header->size();
    unsigned int before = version == 3 && header->compression() ? 4 : 0;
    unsigned int size = header->frameSize();
    if(header_size != 10 || size <= before || data.size() <= header_size + before)
      return header;
    unsigned long long end = std::min<unsigned long long>(data.size(), 0ULL + header_size + size);
    unsigned int after = header_size + before + 1;
    ByteVector flags = data.mid(8, 2);
    flags[1] = static_cast<char>(flags[1] & (version == 3 ? ~0x20 : ~0x40));
    ByteVector clean = header->frameID() +
                       (version == 3 ? ByteVector::fromUInt(size - 1) : ID3v2::SynchData::fromUInt(size - 1)) +
                       flags + data.mid(header_size, before) +
                       data.mid(after, static_cast<unsigned int>(end > after ? end - after : 0));
    auto *clean_header = new ID3v2::Frame::Header(clean, header->version());
    delete header;
    data = clean;
    return clean_header;
  }
};

// TagLib's map from MP4 atom names to the way it reads and writes them (the map itself is protected)
class Mp4Handlers : public MP4::ItemFactory {
public:
  using MP4::ItemFactory::ItemHandlerType;
  Mp4Handlers() {}
  ItemHandlerType type_for(const ByteVector &name) const { return handlerTypeForName(name); }
  static const Mp4Handlers &instance() {
    static const Mp4Handlers handlers;
    return handlers;
  }
};
using Handler = Mp4Handlers::ItemHandlerType;

py::str to_py(const String &s) { return py::str(s.to8Bit(true)); }
py::bytes to_py(const ByteVector &v) { return py::bytes(v.data(), v.size()); }
String to_tl(const std::string &s) { return String(s, String::UTF8); }
ByteVector to_tl_bytes(const std::string &s) {
  if(s.size() > UINT_MAX)
    throw py::value_error("more than 4 GiB of bytes in one value");
  return ByteVector(s.data(), static_cast<unsigned int>(s.size()));
}
ByteVector to_tl_bytes(const py::bytes &b) { return to_tl_bytes(static_cast<std::string>(b)); }

py::list to_py(const StringList &l) {
  py::list out;
  for(const auto &s : l)
    out.append(to_py(s));
  return out;
}

// the payload of the first "data" child of an MP4 item atom's contents (after its own 8-byte header), and its data
// type
ByteVector first_mp4_data(const ByteVector &contents, unsigned int *type = nullptr) {
  unsigned int pos = 0;
  while(pos + 16 <= contents.size()) {
    unsigned int len = contents.toUInt(pos);
    if(len < 8 || len > contents.size() - pos)
      break;
    if(contents.mid(pos + 4, 4) == "data") {
      if(type)
        *type = contents.toUInt(pos + 8) & 0xFFFFFF;
      return len >= 16 ? contents.mid(pos + 16, len - 16) : ByteVector();
    }
    pos += len;
  }
  return ByteVector();
}

unsigned long long unsigned_be(const ByteVector &v) {
  unsigned long long out = 0;
  for(unsigned char c : v)
    out = (out << 8) | c;
  return out;
}

// a big-endian integer of up to 8 bytes, as (negative, magnitude)
std::pair<bool, unsigned long long> be_integer(const ByteVector &v, bool is_signed) {
  unsigned long long u = unsigned_be(v);
  if(!is_signed || v.isEmpty() || !(static_cast<unsigned char>(v[0]) & 0x80))
    return {false, u};
  return {true, v.size() >= 8 ? ~u + 1 : (1ULL << (8 * v.size())) - u};
}

class AudioFile {
public:
  // `ext` (".mp3", ...) names the format when the file's own extension doesn't, as for a file still being written
  AudioFile(const py::object &path_obj, const std::string &ext_override) {
    py::module_ os = py::module_::import("os");
    py::object os_path = os.attr("path");
    py::object fs = os.attr("fspath")(path_obj);
    if(!py::isinstance<py::str>(fs))
      throw py::type_error("path must be a str or os.PathLike[str]");
    py_path_ = fs;
    display_ = fs.attr("encode")("utf-8", "backslashreplace").cast<std::string>();
    // the absolute path with links resolved, so a save replaces the file itself and a chdir() doesn't move it
    py::object real = os_path.attr("realpath")(fs);
#ifdef _WIN32
    real_path_ = real.cast<std::wstring>();
#else
    real_path_ = os.attr("fsencode")(real).cast<std::string>();  // surrogate-escaped names as the bytes they were
#endif
    if(ext_override.empty()) {
      py::object ext = os_path.attr("splitext")(os_path.attr("basename")(fs)).cast<py::tuple>()[1];
      ext_ = ext.attr("encode")("utf-8", "surrogateescape").cast<std::string>();
    } else {
      ext_ = ext_override;
    }
    for(auto &c : ext_)
      c = static_cast<char>(std::tolower(static_cast<unsigned char>(c)));
    open();
  }

  void close() {
    Guard g(mutex_);
    close_handles();
  }

  bool closed() {
    Guard g(mutex_);
    return !file_;
  }

  std::string format() {
    Guard g(mutex_);
    return format_;
  }

  bool read_only() {
    Guard g(mutex_);
    ensure_open();
    return read_only_;
  }

  double length() {
    Guard g(mutex_);
    ensure_open();
    if(length_ms_ >= 0)
      return length_ms_ / 1000.0;
    auto *p = file_->audioProperties();
    return p ? p->lengthInMilliseconds() / 1000.0 : 0.0;
  }
  int bitrate() {
    Guard g(mutex_);
    ensure_open();
    if(bitrate_ >= 0)
      return bitrate_;
    auto *p = file_->audioProperties();
    return p ? p->bitrate() : 0;
  }
  int sample_rate() {
    Guard g(mutex_);
    ensure_open();
    auto *p = file_->audioProperties();
    return p ? p->sampleRate() : 0;
  }
  int channels() {
    Guard g(mutex_);
    ensure_open();
    auto *p = file_->audioProperties();
    return p ? p->channels() : 0;
  }

  // the MD5 of the decoded audio a FLAC file's STREAMINFO carries; None if the encoder left it blank
  py::object flac_md5() {
    Guard g(mutex_);
    ensure_open();
    if(!flac_ || !flac_->audioProperties())
      return py::none();
    ByteVector sig = flac_->audioProperties()->signature();
    if(sig.size() != 16 || sig == ByteVector(16, '\0'))
      return py::none();
    return to_py(sig);
  }

  // ---------- ID3v2 (MP3, AAC, WAV) ----------
  bool has_id3v2() {
    Guard g(mutex_);
    ensure_open();
    return has_id3v2_tag();
  }

  // the version the tag was read as (2, 3 or 4), or None without one
  py::object id3v2_version() {
    Guard g(mutex_);
    ensure_open();
    if(!has_id3v2_tag())
      return py::none();
    return py::int_(id3()->header()->majorVersion());
  }

  py::list id3v2_frames() {
    Guard g(mutex_);
    ensure_open();
    py::list out;
    if(!mpeg_ && !wav_)
      return out;
    for(auto *frame : id3()->frameList())
      out.append(describe(frame));
    return out;
  }

  // remove the frames at these positions in id3v2_frames()
  void id3v2_remove(const std::vector<int> &positions) {
    Guard g(mutex_);
    ensure_open();
    ID3v2::Tag *tag = id3(true);
    // plain pointers: a copy of TagLib's frame list would share its ownership of the frames and delete them
    std::vector<ID3v2::Frame *> frames(tag->frameList().begin(), tag->frameList().end());
    std::vector<bool> marked(frames.size(), false);
    for(int i : positions) {
      if(i < 0 || static_cast<size_t>(i) >= frames.size())
        throw py::index_error("no frame at position " + std::to_string(i));
      marked[static_cast<size_t>(i)] = true;
    }
    for(size_t i = 0; i < frames.size(); i++) {
      if(marked[i]) {
        factory_.originals.erase(frames[i]);
        tag->removeFrame(frames[i], true);
      }
    }
  }

  // add a frame given as its ID and the bytes of its fields in ID3v2.4 form; the bytes are written as given
  void id3v2_add(const std::string &frame_id, const py::bytes &fields) {
    Guard g(mutex_);
    ensure_open();
    ID3v2::Tag *tag = id3(true);
    if(frame_id.size() != 4)
      throw py::value_error("a frame ID has four characters: " + frame_id);
    ByteVector data = to_tl_bytes(fields);
    if(data.isEmpty())
      throw py::value_error("ID3v2 frame fields cannot be empty");
    if(data.size() > MAX_ID3V2_SIZE)
      throw py::value_error("ID3v2 frame exceeds the 256 MiB synchsafe limit");
    ByteVector raw = frame_bytes(ByteVector(frame_id.data(), 4), data);
    ID3v2::Header header;
    header.setMajorVersion(4);
    std::unique_ptr<ID3v2::Frame> frame(ID3v2::FrameFactory::instance()->createFrame(raw, &header));
    if(!frame)
      throw py::value_error("TagLib couldn't make a " + frame_id + " frame from those bytes");
    // TagLib parses some fields short (a comment's text ends at its first zero byte); keep the bytes as given
    ByteVector rendered = frame->render();
    if(rendered.mid(frame->headerSize()) != data)
      factory_.originals[frame.get()] = {data, 4};
    tag->addFrame(frame.release());
  }

  // ---------- MP4 ----------
  py::dict mp4_items() {
    Guard g(mutex_);
    ensure_open();
    py::dict out;
    if(!mp4_)
      return out;
    for(const auto &[key, item] : mp4_->tag()->itemMap())
      out[to_py(key)] = mp4_value(item);
    return out;
  }

  // set an item to a value TagLib writes back as it is given, judged by the item's name; an empty list removes it
  void mp4_set(const std::string &name, const py::object &value) {
    Guard g(mutex_);
    ensure_open();
    need(mp4_, "MP4");
    String key = mp4_key(name);
    check_not_gnre(key);
    // Use the concrete list/tuple operations below. Python overrides must not run while this File is locked.
    if(py::isinstance<py::list>(value) && PyList_GET_SIZE(value.ptr()) == 0) {
      mp4_->tag()->removeItem(key);
    } else {
      MP4::Item existing = mp4_->tag()->contains(key) ? mp4_->tag()->item(key) : MP4::Item();
      mp4_->tag()->setItem(key, mp4_item(name, key, value, existing));
    }
    mp4_unsafe_.erase(key.to8Bit(true));
  }
  void mp4_remove(const std::string &name) {
    Guard g(mutex_);
    ensure_open();
    need(mp4_, "MP4");
    check_not_gnre(to_tl(name));
    mp4_->tag()->removeItem(to_tl(name));
    mp4_unsafe_.erase(name);
  }

  static void check_not_gnre(const String &key) {
    if(key == "gnre")
      throw py::value_error("TagLib reads gnre as \xc2\xa9gen; set \xc2\xa9gen to the genre's name instead");
  }

  // ---------- Vorbis comments (FLAC, Ogg Vorbis, Opus) ----------
  // [(name, value)] in the file's order, as they are written
  py::list xiph_fields() {
    Guard g(mutex_);
    ensure_open();
    py::list out;
    for(const auto &c : comments_)
      out.append(py::make_tuple(decode(c.key), decode(c.value)));
    return out;
  }

  // Replace every field named `name` (ignoring case) with `values`, added at the end as other tag editors do
  void xiph_set(const std::string &name, const std::vector<std::string> &values) {
    Guard g(mutex_);
    remove_comments(name);
    for(const auto &v : values)
      comments_.push_back({ByteVector(name.data(), static_cast<unsigned int>(name.size())), to_tl_bytes(v), true});
  }

  void xiph_remove(const std::string &name) {
    Guard g(mutex_);
    remove_comments(name);
  }

  // Save the tags. An ID3v2 tag is saved as `id3v2_version` (3 or 4); other tags in the file are left as they are,
  // except an MP3's ID3v1 tag, whose fields are updated from the ID3v2 tag's, as other tag editors do.
  void save(int id3v2_version) {
    Guard g(mutex_);
    ensure_open();
    if(id3v2_version != 3 && id3v2_version != 4)
      throw py::value_error("ID3v2 version 3 or 4");
    if(read_only_)
      raise_os_error(EACCES);
    check_unchanged();

    // everything that can be refused is refused here, before the disk is touched
    auto version = id3v2_version == 3 ? ID3v2::v3 : ID3v2::v4;
    ByteVector new_data;  // a WAV file's ID3v2 tag, a FLAC file's comment block
    if(mpeg_ || wav_) {
      if(wav_ && riff_layout_.id3_count > 1)
        throw Error("can't save " + display_ + ": the WAVE file has multiple ID3v2 chunks");
      check_id3v2_frames();
      // read before keep_original_frames() turns typed frames into UnknownFrames, which Tag::title() etc. don't read
      Id3v1Fields v1_fields = mpeg_ && mpeg_->hasID3v1Tag() ? id3v1_fields() : Id3v1Fields{};
      keep_original_frames(id3v2_version);
      try {
        // rendered here to check its size; TagLib renders an MP3's tag again as it saves it
        ByteVector rendered = id3(true)->isEmpty() ? ByteVector() : id3(true)->render(version);
        check_id3v2_size(rendered);
        if(wav_)
          new_data = rendered;
      } catch(...) {
        restore_frames();
        throw;
      }
      if(mpeg_ && mpeg_->hasID3v1Tag())
        update_id3v1(v1_fields);
    } else if(ogg_) {
      if(ogg_multiplexed_)
        throw Error("can't save " + display_ + ": its Ogg streams are multiplexed, and TagLib would write the "
                    "comment packet over the other streams' pages");
      ogg_->setPacket(1, comment_prefix_ + render_comments());
    } else if(flac_) {
      new_data = render_comments();
      if(new_data.size() > MAX_FLAC_BLOCK_SIZE)
        throw Error("the Vorbis comments would take " + std::to_string(new_data.size()) +
                    " bytes, more than a FLAC metadata block holds (16 MiB - 1)");
      if(flac_has_comment_block_ ? new_data == flac_comment_block_ : comments_.empty())
        return;  // nothing to write
    } else if(mp4_ && !mp4_unsafe_.empty()) {
      std::string what;
      for(const auto &[key, reason] : mp4_unsafe_)
        what += (what.empty() ? "" : "; ") + ("'" + key + "' ") + reason;
      throw Error("saving " + display_ + " would lose MP4 data TagLib can't write back (" + what +
                  "); set or remove those items first");
    }

    Failure failure;
    {
      py::gil_scoped_release release;
      failure = write_copy_and_replace(version, new_data);
    }
    if(failure.err || !failure.message.empty()) {
      try {
        open();  // the in-memory tags may be half-saved; read the file as it still is
      } catch(py::error_already_set &) {
      } catch(std::exception &) {
      }
      if(failure.err)
        raise_os_error(failure.err);
      throw Error(failure.message);
    }
    open();
  }

private:
  struct Failure {
    int err = 0;          // an I/O error: OSError
    std::string message;  // anything else: Error
  };

  // ---------- opening ----------
  // (re)read the file: after saving too, so in-memory state matches disk
  void open() {
    close_handles();
    int fd = sys::open_read(real_path_);
    if(fd < 0)
      raise_os_error(errno);
    sys::Identity id;
    if(!sys::identity(fd, id)) {
      int e = errno;
      sys::close_fd(fd);
      raise_os_error(e);
    }
    if(id.is_dir()) {
      sys::close_fd(fd);
      raise_os_error(EISDIR);
    }
    if(!id.is_regular()) {
      sys::close_fd(fd);
      throw Error("not a regular file: " + display_);
    }
    identity_ = id;
    read_only_ = !sys::writable(real_path_);
    stream_ = std::make_unique<CheckedStream>(fd, real_path_);
    try {
      if(ext_ == ".mp3" || ext_ == ".aac") {
        mpeg_ = new MPEG::File(stream_.get(), true, AudioProperties::Accurate, &factory_);
        file_.reset(mpeg_);
        format_ = ext_ == ".mp3" ? "MP3" : "AAC";
      } else if(ext_ == ".flac") {
        flac_ = new FLAC::File(stream_.get(), true, AudioProperties::Accurate);
        file_.reset(flac_);
        format_ = "FLAC";
      } else if(ext_ == ".ogg") {
        ogg_ = new Ogg::Vorbis::File(stream_.get(), true, AudioProperties::Accurate);
        file_.reset(ogg_);
        comment_prefix_ = ByteVector("\x03vorbis", 7);
        format_ = "OggVorbis";
      } else if(ext_ == ".opus") {
        ogg_ = new Ogg::Opus::File(stream_.get(), true, AudioProperties::Accurate);
        file_.reset(ogg_);
        comment_prefix_ = ByteVector("OpusTags", 8);
        format_ = "OggOpus";
      } else if(ext_ == ".m4a" || ext_ == ".mp4") {
        mp4_ = new MP4::File(stream_.get(), true, AudioProperties::Accurate);
        file_.reset(mp4_);
        format_ = "MP4";
      } else if(ext_ == ".wav") {
        format_ = "WAVE";
        riff_layout_ = scan_riff(*stream_);
        // The RIFF container may be followed by unrelated bytes. Give TagLib the same extent as the writer.
        stream_->set_read_limit(8LL + riff_layout_.riff_size);
        stream_->seek(0);
        wav_ = new RIFF::WAV::File(stream_.get(), true, AudioProperties::Accurate, &factory_);
        file_.reset(wav_);
        stream_->set_read_limit(-1);
      } else {
        throw Error("not an audio format taglib_pybind reads: " + display_);
      }
      if(!file_->isValid())
        throw Error("not a valid " + format_ + " file: " + display_);
      if(mpeg_ && mpeg_->firstFrameOffset() < 0)  // TagLib takes any file as MPEG; one without a frame isn't audio
        throw Error("no " + format_ + " audio in " + display_);
      if(wav_)
        check_wav_audio();
      if(flac_)
        read_flac_comments();
      if(ogg_) {
        parse_comments(ogg_->packet(1), comment_prefix_, "the comment packet");
        scan_ogg_streams();
      }
      if(mp4_)
        scan_mp4_items();
      if(stream_->error())
        raise_os_error(stream_->error());
    } catch(...) {
      close_handles();
      throw;
    }
  }

  void close_handles() {
    comments_.clear();
    comment_prefix_.clear();
    comment_vendor_.clear();
    comment_rest_.clear();
    flac_comment_block_.clear();
    flac_has_comment_block_ = false;
    ogg_multiplexed_ = false;
    length_ms_ = -1;
    bitrate_ = -1;
    mp4_unsafe_.clear();
    riff_layout_ = {};
    factory_.originals.clear();
    frames_before_save_.clear();
    replaced_frames_.clear();
    mpeg_ = nullptr;
    flac_ = nullptr;
    mp4_ = nullptr;
    wav_ = nullptr;
    ogg_ = nullptr;
    file_.reset();
    stream_.reset();
  }

  void ensure_open() const {
    if(!file_)
      throw py::value_error("I/O operation on closed file");
  }

  [[noreturn]] void raise_os_error(int err) const {
    errno = err;
    PyErr_SetFromErrnoWithFilenameObject(PyExc_OSError, py_path_.ptr());
    throw py::error_already_set();
  }

  // the file on disk is still the one this File read, as it read it
  void check_unchanged() {
    sys::Identity now, at_path;
    if(!sys::identity(stream_->original_fd(), now))
      raise_os_error(errno);
    if(!sys::path_identity(real_path_, at_path)) {
      if(errno == ENOENT)
        throw Error(display_ + " was moved or deleted after it was opened");
      raise_os_error(errno);
    }
    if(!at_path.same_file(now))
      throw Error(display_ + " was replaced after it was opened; open it again to save it");
    if(!now.same_content(identity_))
      throw Error(display_ + " was changed after it was opened; open it again to save it");
  }

  // ---------- saving ----------
  // Copy the file next to itself, write the copy, flush it and rename it over the file. Runs without the GIL.
  Failure write_copy_and_replace(ID3v2::Version version, const ByteVector &new_data) {
    Failure f;
    sys::Path tmp;
    int tmp_fd = sys::make_temp(real_path_, tmp);
    if(tmp_fd < 0) {
      f.err = errno ? errno : EIO;
      return f;
    }
    auto discard = [&](int err) {
      if(tmp_fd >= 0)
        sys::close_fd(tmp_fd);
      sys::remove_file(tmp);
      f.err = err ? err : EIO;
      return f;
    };
    if(int e = sys::copy_file(stream_->original_fd(), tmp_fd, identity_.size))
      return discard(e);

    stream_->redirect(tmp_fd);
    bool ok = true;
    try {
      if(mpeg_) {
        int tags = MPEG::File::ID3v2 | (mpeg_->hasID3v1Tag() ? MPEG::File::ID3v1 : 0);
        ok = mpeg_->save(tags, TagLib::File::StripNone, version, TagLib::File::DoNotDuplicate);
      } else if(wav_) {
        write_wav_id3v2(new_data);
      } else if(ogg_) {
        ok = ogg_->Ogg::File::save();  // the Ogg layer's own save, which writes the packet as set
      } else if(flac_) {
        write_flac_comments(new_data);
      } else {
        ok = file_->save();
      }
    } catch(const std::exception &e) {
      f.message = e.what();
    }
    if(stream_->error())
      return discard(stream_->error());
    if(!f.message.empty() || !ok) {
      if(f.message.empty())
        f.message = "TagLib couldn't save " + display_;
      sys::close_fd(tmp_fd);
      sys::remove_file(tmp);
      return f;
    }
    if(!sys::copy_metadata(tmp_fd, identity_) || !sys::sync_fd(tmp_fd))
      return discard(errno);
    int closed = sys::close_fd(tmp_fd);
    tmp_fd = -1;
    if(closed != 0)
      return discard(errno);

    // let go of the original first: Windows can't replace a file that is open
    mpeg_ = nullptr;
    flac_ = nullptr;
    mp4_ = nullptr;
    wav_ = nullptr;
    ogg_ = nullptr;
    file_.reset();
    stream_.reset();
    if(!sys::replace(tmp, real_path_))
      return discard(errno);
    sys::sync_dir(real_path_);
    return f;
  }

  // ---------- ID3 ----------
  bool has_id3v2_tag() const {
    if(mpeg_)
      return mpeg_->hasID3v2Tag();
    if(wav_)
      return wav_->hasID3v2Tag();
    return false;
  }

  ID3v2::Tag *id3(bool create = false) const {
    if(mpeg_)
      return mpeg_->ID3v2Tag(create);
    if(wav_)
      return wav_->ID3v2Tag();
    throw Error(format_ + " files have no ID3v2 tag here");
  }

  struct Id3v1Fields {
    String title, artist, album, comment, genre;
    unsigned int year = 0, track = 0;
  };

  Id3v1Fields id3v1_fields() const {
    const ID3v2::Tag *v2 = id3(true);
    return {v2->title(), v2->artist(), v2->album(), v2->comment(), v2->genre(), v2->year(), v2->track()};
  }

  // Fields the ID3v2 tag has go to the ID3v1 tag; fields it lacks are left as the ID3v1 tag has them
  void update_id3v1(const Id3v1Fields &v2) {
    ID3v1::Tag *v1 = mpeg_->ID3v1Tag(true);
    if(!v1)
      return;
    if(!v2.title.isEmpty())
      v1->setTitle(v2.title);
    if(!v2.artist.isEmpty())
      v1->setArtist(v2.artist);
    if(!v2.album.isEmpty())
      v1->setAlbum(v2.album);
    if(!v2.comment.isEmpty())
      v1->setComment(v2.comment);
    if(!v2.genre.isEmpty())
      v1->setGenre(v2.genre);
    if(v2.year != 0)
      v1->setYear(v2.year);
    if(v2.track != 0)
      v1->setTrack(v2.track);
  }

  void check_id3v2_frames() const {
    for(auto *frame : id3(true)->frameList()) {
      const auto *h = frame->header();
      // TagLib writes frame headers without flags, so these would be written as garbage (this build has no zlib)
      if(h->encryption() || h->compression()) {
        std::string id(frame->frameID().data(), frame->frameID().size());
        throw Error("ID3v2 frame " + id + " is " + (h->encryption() ? "encrypted" : "compressed") +
                    ", which TagLib can't write back; remove it with id3v2_remove() to save " + display_);
      }
    }
  }

  void check_id3v2_size(const ByteVector &rendered) const {
    if(rendered.size() > ID3v2::Header::size() &&
       rendered.size() - ID3v2::Header::size() > MAX_ID3V2_SIZE)
      throw Error("the ID3v2 tag would be " + std::to_string(rendered.size()) +
                  " bytes, more than the 256 MiB its size field holds");
  }

  // Put back the bytes of the frames TagLib would write differently, in their places, and keep the frames ID3v2.4
  // retired when the tag is saved as ID3v2.3. The frames replaced are kept until the file is read again, so that
  // restore_frames() can put them back if the save is refused.
  void keep_original_frames(int target_version) {
    ID3v2::Tag *tag = id3(true);
    std::vector<ID3v2::Frame *> frames(tag->frameList().begin(), tag->frameList().end());
    std::vector<std::unique_ptr<ID3v2::Frame>> replacements(frames.size());
    bool changed = false;

    for(size_t i = 0; i < frames.size(); i++) {
      ID3v2::Frame *frame = frames[i];
      ByteVector fid = frame->frameID();
      auto *unknown = dynamic_cast<ID3v2::UnknownFrame *>(frame);
      bool retired = target_version == 3 && unknown && matches_id(fid, RETIRED_IN_V24);
      auto kept = factory_.originals.find(frame);

      if(kept != factory_.originals.end()) {
        const OriginalFrame &orig = kept->second;
        if(orig.fields.isEmpty()) {
          // a grouped frame with no fields: TagLib leaves an empty frame out (a typed one would gain a byte)
          replacements[i] = std::make_unique<ID3v2::UnknownFrame>(frame_bytes(fid, orig.fields));
        } else if(target_version == 3) {
          if(fid == "TCON") {
            // TagLib's downgradeFrames() drops UnknownFrame("TCON"); re-parsing via TextIdentificationFrame
            // directly bypasses FrameFactory::updateGenre() while still letting TagLib downgrade text encoding.
            replacements[i] = std::make_unique<ID3v2::TextIdentificationFrame>(frame_bytes(fid, orig.fields));
          } else if(!matches_id(fid, DOWNGRADE_TEXT_FRAMES) &&
                    !(orig.version == 4 && has_v24_only_encoding(frame, orig.fields))) {
            replacements[i] = std::make_unique<ID3v2::UnknownFrame>(frame_bytes(fid, orig.fields));
          }
        } else {
          replacements[i] = std::make_unique<ID3v2::UnknownFrame>(frame_bytes(fid, orig.fields));
        }
      } else if(retired) {
        replacements[i] = std::make_unique<ID3v2::UnknownFrame>(frame_bytes(fid, unknown->data()));
      }
      changed = changed || replacements[i];
    }
    if(!changed)
      return;
    // Everything that can throw is done; swap the frames in place, keeping their order
    replaced_frames_.reserve(replaced_frames_.size() + frames.size());
    frames_before_save_ = frames;
    for(auto *frame : frames)
      tag->removeFrame(frame, false);
    for(size_t i = 0; i < frames.size(); i++) {
      if(replacements[i]) {
        tag->addFrame(replacements[i].release());
        replaced_frames_.emplace_back(frames[i]);
      } else {
        tag->addFrame(frames[i]);
      }
    }
  }

  // undo keep_original_frames()
  void restore_frames() {
    if(frames_before_save_.empty())
      return;
    ID3v2::Tag *tag = id3(true);
    std::vector<ID3v2::Frame *> now(tag->frameList().begin(), tag->frameList().end());
    for(auto *frame : now)
      tag->removeFrame(frame, false);
    for(auto *frame : now) {
      if(std::find(frames_before_save_.begin(), frames_before_save_.end(), frame) == frames_before_save_.end())
        delete frame;  // a replacement
    }
    for(auto &frame : replaced_frames_)
      frame.release();  // back in the tag, which owns it again
    for(auto *frame : frames_before_save_)
      tag->addFrame(frame);
    replaced_frames_.clear();
    frames_before_save_.clear();
  }

  // ---------- WAV ----------
  struct RiffChunk {
    ByteVector id;
    long long offset;  // of the chunk's 8-byte header
    unsigned int size;
  };
  struct RiffLayout {
    unsigned int riff_size = 0;
    size_t id3_count = 0;
    long long append_at = 12;  // where a new chunk goes: after the last whole chunk
    bool pad_missing = false;  // the final subchunk is odd-sized and lacks its pad byte
    std::vector<RiffChunk> chunks;
  };

  RiffLayout scan_riff(IOStream &s) const {
    RiffLayout l;
    s.seek(0);
    ByteVector h = s.readBlock(12);
    if(h.size() >= 4 && (h.mid(0, 4) == "RF64" || h.mid(0, 4) == "BW64"))
      throw Error("RF64 and BW64 WAVE files (those over 4 GiB) aren't supported");
    if(h.size() < 12 || h.mid(0, 4) != "RIFF" || h.mid(8, 4) != "WAVE")
      throw Error("not a RIFF WAVE file");
    l.riff_size = h.toUInt(4, false);
    long long file_len = s.length();
    long long end = 8LL + l.riff_size;
    if(end < 12 || end > file_len)
      throw Error("the declared RIFF size of the WAVE file does not fit: " + display_);
    long long pos = 12;
    while(pos + 8 <= end) {
      if(l.chunks.size() >= 50000)  // TagLib 2.3.2's RIFF reader's limit
        throw Error("too many WAVE chunks: " + display_);
      s.seek(pos);
      ByteVector ch = s.readBlock(8);
      if(ch.size() < 8)
        throw Error("the WAVE chunk header is cut short: " + display_);
      unsigned int size = ch.toUInt(4, false);
      long long next = pos + 8 + size;
      if(next > end)
        throw Error("a WAVE chunk extends beyond the declared RIFF size: " + display_);
      ByteVector id = ch.mid(0, 4);
      if(std::any_of(id.begin(), id.end(), [](unsigned char c) { return c < 32 || c > 127; }))
        throw Error("invalid WAVE chunk name: " + display_);
      l.chunks.push_back({id, pos, size});
      if(id == "ID3 " || id == "id3 ")
        l.id3_count++;
      if((size & 1) && next == end) {
        l.pad_missing = true;
        pos = next;
        break;
      }
      pos = next + (size & 1);
    }
    if(pos != end)
      throw Error("the WAVE chunk header is cut short: " + display_);
    l.append_at = pos;
    return l;
  }

  void check_wav_audio() {
    auto has = [&](const char *id) {
      return std::any_of(riff_layout_.chunks.begin(), riff_layout_.chunks.end(),
                         [&](const RiffChunk &c) { return c.id == id; });
    };
    auto *p = wav_->audioProperties();
    if(!has("fmt ") || !has("data") || !p || p->channels() == 0 || p->sampleRate() == 0)
      throw Error("no WAVE audio in " + display_);
  }

  // replace the file's first ID3 chunk with `tag` (removed when empty), or add one at the end
  void write_wav_id3v2(const ByteVector &tag) {
    const auto &l = riff_layout_;
    auto existing = std::find_if(l.chunks.begin(), l.chunks.end(),
                                 [](const RiffChunk &c) { return c.id == "ID3 " || c.id == "id3 "; });
    auto chunk_bytes = [&](const ByteVector &id) {
      ByteVector c = id + ByteVector::fromUInt(tag.size(), false) + tag;
      if(tag.size() & 1)
        c.append('\0');
      return c;
    };
    long long delta;
    if(existing != l.chunks.end()) {
      ByteVector chunk = tag.isEmpty() ? ByteVector() : chunk_bytes(existing->id);
      long long old_len = 8LL + existing->size + (existing->size & 1);
      old_len = std::min<long long>(old_len, l.append_at - existing->offset);
      stream_->insert(chunk, existing->offset, static_cast<size_t>(old_len));
      delta = static_cast<long long>(chunk.size()) - old_len;
    } else if(!tag.isEmpty()) {
      ByteVector chunk = (l.pad_missing ? ByteVector(1, '\0') : ByteVector()) + chunk_bytes("ID3 ");
      stream_->insert(chunk, l.append_at, 0);
      delta = chunk.size();
    } else {
      return;
    }
    long long riff_size = static_cast<long long>(l.riff_size) + delta;
    if(riff_size < 4 || riff_size > static_cast<long long>(UINT_MAX))
      throw Error("the WAVE file would be larger than a RIFF file can be");
    stream_->seek(4);
    stream_->writeBlock(ByteVector::fromUInt(static_cast<unsigned int>(riff_size), false));
  }

  // ---------- FLAC ----------
  struct FlacBlock {
    int type;
    long long offset;  // of the block's 4-byte header
    unsigned int length;
  };
  struct FlacLayout {
    long long start = 0;  // the first metadata block, after "fLaC"
    long long end = 0;    // the first byte after the last metadata block
    std::vector<FlacBlock> blocks;
  };

  FlacLayout scan_flac() {
    IOStream &s = *stream_;
    long long file_len = s.length();
    long long pos = 0;
    while(true) {  // ID3v2 tags some apps put first
      s.seek(pos);
      ByteVector h = s.readBlock(10);
      if(h.size() < 10 || !h.startsWith("ID3"))
        break;
      pos += 10 + ID3v2::SynchData::toUInt(h.mid(6, 4)) + ((h[5] & 0x10) ? 10 : 0);
    }
    s.seek(pos);
    if(s.readBlock(4) != "fLaC") {
      pos = file_->find("fLaC", pos);
      if(pos < 0)
        throw Error("no FLAC metadata in " + display_);
    }
    FlacLayout l;
    l.start = pos + 4;
    pos = l.start;
    for(bool last = false; !last;) {
      s.seek(pos);
      ByteVector h = s.readBlock(4);
      if(h.size() < 4)
        throw Error("the FLAC metadata of " + display_ + " is cut short");
      last = (h[0] & 0x80) != 0;
      int type = h[0] & 0x7F;
      unsigned int length = h.toUInt(1, 3, true);
      if(type == 127 || pos + 4 + length > file_len)
        throw Error("the FLAC metadata of " + display_ + " is damaged");
      l.blocks.push_back({type, pos, length});
      pos += 4 + length;
    }
    l.end = pos;
    if(l.blocks.front().type != 0)
      throw Error("the FLAC metadata of " + display_ + " doesn't start with STREAMINFO");
    return l;
  }

  void read_flac_comments() {
    FlacLayout l = scan_flac();
    for(const auto &b : l.blocks) {
      if(b.type == 4) {
        stream_->seek(b.offset + 4);
        flac_comment_block_ = stream_->readBlock(b.length);
        flac_has_comment_block_ = true;
        parse_comments(flac_comment_block_, ByteVector(), "the comment block");
        return;
      }
    }
  }

  static ByteVector flac_block(int type, const ByteVector &data, bool last) {
    ByteVector h = ByteVector::fromUInt(data.size());  // the length's 3 low bytes follow the type byte
    h[0] = static_cast<char>((last ? 0x80 : 0) | type);
    return h + data;
  }

  // rewrite the metadata blocks: the comment block replaced (or added after STREAMINFO), the others as they are,
  // padding gathered at the end so that the audio stays where it is when it can
  void write_flac_comments(const ByteVector &comments) {
    FlacLayout l = scan_flac();
    bool had_comments = std::any_of(l.blocks.begin(), l.blocks.end(), [](const FlacBlock &b) { return b.type == 4; });
    std::vector<std::pair<int, ByteVector>> blocks;
    bool placed = false;
    for(const auto &b : l.blocks) {
      if(b.type == 1)
        continue;
      if(b.type == 4 && !placed) {
        blocks.emplace_back(4, comments);
        placed = true;
        continue;
      }
      stream_->seek(b.offset + 4);
      blocks.emplace_back(b.type, stream_->readBlock(b.length));
      if(b.type == 0 && !had_comments && !placed) {
        blocks.emplace_back(4, comments);
        placed = true;
      }
    }
    long long old_size = l.end - l.start;
    long long new_size = 0;
    for(const auto &b : blocks)
      new_size += 4 + b.second.size();
    if(new_size + 4 <= old_size) {
      // what's left becomes padding, in blocks no longer than a block's length field allows
      for(long long left = old_size - new_size; left > 0;) {
        long long n = std::min<long long>(left - 4, MAX_FLAC_BLOCK_SIZE);
        if(left - 4 - n > 0 && left - 4 - n < 4)
          n -= 4;  // leave room for the next block's header
        blocks.emplace_back(1, ByteVector(static_cast<unsigned int>(n), '\0'));
        left -= 4 + n;
      }
    } else if(new_size != old_size) {
      blocks.emplace_back(1, ByteVector(FLAC_NEW_PADDING, '\0'));
    }
    ByteVector out;
    for(size_t i = 0; i < blocks.size(); i++)
      out.append(flac_block(blocks[i].first, blocks[i].second, i + 1 == blocks.size()));
    stream_->insert(out, l.start, static_cast<size_t>(old_size));
  }

  // ---------- Vorbis comments ----------
  void remove_comments(const std::string &name) {
    ensure_open();
    if(!ogg_ && !flac_)
      throw Error(format_ + " files have no Vorbis comments");
    if(!valid_name(name))
      throw py::value_error("a Vorbis comment name is 1 or more ASCII 0x20..0x7D characters without '=': " + name);
    ByteVector upper = upper_ascii(ByteVector(name.data(), static_cast<unsigned int>(name.size())));
    std::vector<Comment> kept;
    kept.reserve(comments_.size());
    for(auto &c : comments_)
      if(!c.has_equals || upper_ascii(c.key) != upper)
        kept.push_back(std::move(c));
    comments_.swap(kept);
  }

  static bool valid_name(const std::string &name) {
    if(name.empty())
      return false;
    for(unsigned char c : name)
      if(c < 0x20 || c > 0x7D || c == '=')
        return false;
    return true;
  }

  static ByteVector upper_ascii(ByteVector v) {
    for(auto &c : v)
      c = static_cast<char>(std::toupper(static_cast<unsigned char>(c)));
    return v;
  }

  static py::str decode(const ByteVector &v) {
    PyObject *s = PyUnicode_DecodeUTF8(v.data(), static_cast<Py_ssize_t>(v.size()), "replace");
    if(!s)
      throw py::error_already_set();
    return py::reinterpret_steal<py::str>(s);
  }

  // the comments: `prefix`, vendor string, then each "NAME=value" with its length; anything after (Vorbis's framing
  // bit, Opus padding) is kept as it is
  void parse_comments(const ByteVector &packet, const ByteVector &prefix, const std::string &what) {
    if(!prefix.isEmpty() && !packet.startsWith(prefix))
      throw Error("no comment packet where Ogg puts it: " + display_);
    unsigned int at = prefix.size();
    auto take = [&](unsigned int n) {
      if(n > packet.size() - at)
        throw Error(what + " is cut short: " + display_);
      ByteVector out = packet.mid(at, n);
      at += n;
      return out;
    };
    comment_vendor_ = take(take(4).toUInt(false));
    unsigned int count = take(4).toUInt(false);
    if(count > (packet.size() - at) / 4)
      throw Error(what + " is cut short: " + display_);
    comments_.reserve(count);
    for(unsigned int i = 0; i < count; i++) {
      ByteVector entry = take(take(4).toUInt(false));
      int eq = entry.find('=');
      if(eq < 0)
        comments_.push_back({entry, ByteVector(), false});  // not a comment: kept verbatim without '='
      else
        comments_.push_back({entry.mid(0, eq), entry.mid(eq + 1), true});
    }
    comment_rest_ = packet.mid(at);
  }

  ByteVector render_comments() const {
    ByteVector v = ByteVector::fromUInt(comment_vendor_.size(), false) + comment_vendor_;
    v.append(ByteVector::fromUInt(static_cast<unsigned int>(comments_.size()), false));
    for(const auto &c : comments_) {
      ByteVector entry = c.key;
      if(c.has_equals) {
        entry.append('=');
        entry.append(c.value);
      }
      v.append(ByteVector::fromUInt(entry.size(), false));
      v.append(entry);
    }
    v.append(comment_rest_);
    return v;
  }

  // ---------- Ogg ----------
  // Walk the pages. TagLib reads the tags of the first stream whose identification header is this format's (in a
  // file with video, that need not be the first stream). Other streams' pages interleaved with that stream's can't
  // be written by TagLib's Ogg layer, and in a file with other streams (chained or interleaved) TagLib takes the
  // length from the first and last pages of the file, which may be another stream's. Here the length is the tagged
  // stream's.
  void scan_ogg_streams() {
    IOStream &s = *stream_;
    long long file_len = s.length();
    long long start = file_->find("OggS");
    if(start < 0)
      return;
    const ByteVector magic = format_ == "OggOpus" ? ByteVector("OpusHead", 8) : ByteVector("\x01vorbis", 7);
    struct PageInfo {
      unsigned char flags;
      long long granule;
      unsigned int serial;
      long long size;
    };
    // the page at `pos`, and (when `body` isn't null) the start of its body
    auto read_page = [&](long long pos, PageInfo &page, ByteVector *body) {
      if(pos + 27 > file_len)
        return false;
      s.seek(pos);
      ByteVector h = s.readBlock(27);
      if(h.size() < 27 || !h.startsWith("OggS"))
        return false;
      unsigned int nseg = static_cast<unsigned char>(h[26]);
      ByteVector lacing = s.readBlock(nseg);
      if(lacing.size() < nseg)
        return false;
      long long body_size = 0;
      for(unsigned char c : lacing)
        body_size += c;
      page = {static_cast<unsigned char>(h[5]), h.toLongLong(6, false), h.toUInt(14, false), 27 + nseg + body_size};
      if(pos + page.size > file_len)
        return false;
      if(body)
        *body = s.readBlock(static_cast<size_t>(std::min<long long>(body_size, magic.size())));
      return true;
    };

    // the stream TagLib reads: beginning-of-stream pages all come first
    unsigned int serial = 0, streams = 0;
    bool found = false;
    PageInfo page;
    ByteVector body;
    for(long long pos = start; read_page(pos, page, &body) && (page.flags & 0x02); pos += page.size) {
      streams++;
      if(!found && body.startsWith(magic)) {
        serial = page.serial;
        found = true;
      }
    }
    if(!found)
      return;
    // One stream at the start, which the file's last page belongs to: no other stream follows it, as the last page
    // of a chained file is another stream's. TagLib's figures stand, and the rest of the file needn't be read.
    const Ogg::PageHeader *last = ogg_->lastPageHeader();
    if(streams == 1 && last && last->streamSerialNumber() == serial)
      return;

    bool started = false, ended = false, others = false;
    long long first_granule = -1, last_granule = -1, stream_bytes = 0;
    for(long long pos = start; read_page(pos, page, nullptr); pos += page.size) {
      if(page.serial == serial && !ended) {
        if(!started)
          first_granule = page.granule;
        started = true;
        if(page.granule != -1)
          last_granule = page.granule;
        stream_bytes += page.size;
        if(page.flags & 0x04)
          ended = true;
      } else if(page.serial != serial) {
        others = true;
        if(started && !ended)
          ogg_multiplexed_ = true;
      }
    }
    if(!others)
      return;  // TagLib's figures are the only stream's
    auto *props = file_->audioProperties();
    int rate = props ? props->sampleRate() : 0;
    length_ms_ = 0;
    bitrate_ = 0;
    if(first_granule < 0 || last_granule < 0)
      return;
    long long frames = last_granule - first_granule;
    unsigned int header_packets = 3;
    if(format_ == "OggOpus") {
      ByteVector head = ogg_->packet(0);
      frames -= head.size() >= 12 ? head.toUShort(10, false) : 0;
      rate = 48000;
      header_packets = 2;
    }
    if(rate <= 0 || frames <= 0)
      return;
    double ms = static_cast<double>(frames) * 1000.0 / rate;
    if(ms >= static_cast<double>(INT_MAX))
      return;
    length_ms_ = static_cast<int>(ms + 0.5);
    for(unsigned int i = 0; i < header_packets; i++)
      stream_bytes -= ogg_->packet(i).size();
    double kbps = static_cast<double>(stream_bytes) * 8.0 / ms;
    if(ms > 0 && stream_bytes > 0 && kbps < static_cast<double>(INT_MAX))
      bitrate_ = static_cast<int>(kbps + 0.5);
  }

  // ---------- MP4 ----------
  template <typename T>
  void need(T *p, const std::string &what) const {
    if(!p)
      throw Error(format_ + " files have no " + what + " tags");
  }

  // Note the item atoms TagLib would drop or change when it writes the tag again: a save is refused while the
  // caller hasn't set or removed them.
  void scan_mp4_items() {
    MP4::Atoms atoms(file_.get());
    MP4::Atom *ilst = atoms.find("moov", "udta", "meta", "ilst");
    if(!ilst)
      return;
    const MP4::ItemFactory *factory = MP4::ItemFactory::instance();
    std::set<std::string> seen;
    for(const auto *atom : ilst->children()) {
      if(atom->length() < 8)
        continue;
      file_->seek(atom->offset() + 8);
      ByteVector contents = file_->readBlock(static_cast<size_t>(atom->length() - 8));
      auto [name, item] = factory->parseItem(atom, contents);
      std::string key = name.to8Bit(true);
      std::string problem = mp4_atom_problem(atom->name(), contents, name, item);
      if(problem.empty() && item.isValid() && !seen.insert(key).second)
        problem = "is stored more than once, and TagLib keeps only the first";
      if(!problem.empty())
        mp4_unsafe_.emplace(key, problem);
    }
  }

  static std::string mp4_atom_problem(const ByteVector &atom_name, const ByteVector &contents, const String &name,
                                      const MP4::Item &item) {
    if(!item.isValid())
      return atom_name == "gnre" ? "" : "can't be read by TagLib, which would drop it";
    bool freeform = atom_name == "----";
    if(!freeform && atom_name.find('\0') >= 0)
      return "has a zero byte in its name, which TagLib would truncate";
    size_t data_count = 0;
    std::vector<ByteVector> data;
    std::set<unsigned int> types;
    for(unsigned int pos = 0; contents.size() - pos >= 8;) {
      unsigned int len = contents.toUInt(pos);
      if(len < 8 || len > contents.size() - pos)
        break;
      ByteVector child = contents.mid(pos + 4, 4);
      if(child == "data") {
        data_count++;
        if(item.type() == MP4::Item::Type::StringList)
          data.push_back(len >= 16 ? contents.mid(pos + 16, len - 16) : ByteVector());
        if(len >= 12)
          types.insert(contents.toUInt(pos + 8));
      } else if(freeform && len >= 12 && (child == "mean" || child == "name")) {
        ByteVector key_part = contents.mid(pos + 12, len - 12);
        if(String(key_part, String::UTF8).data(String::UTF8) != key_part)
          return "has a name TagLib would change";
      }
      pos += len;
    }
    if(freeform) {
      if(StringList::split(name, ":").size() != 3)
        return "has a ':' in its name, which TagLib can't write back";
      if(types.size() > 1)
        return "has values of different data types, which TagLib would write as one type";
    }
    size_t values = 1;
    switch(item.type()) {
    case MP4::Item::Type::StringList: {
      const StringList strings = item.toStringList();
      values = strings.size();
      if(values == data.size()) {
        size_t i = 0;
        for(const auto &s : strings) {
          if(s.data(String::UTF8) != data[i++])
            return "has text TagLib would change";
        }
      }
      break;
    }
    case MP4::Item::Type::ByteVectorList:
      values = item.toByteVectorList().size();
      break;
    case MP4::Item::Type::CoverArtList:
      values = item.toCoverArtList().size();
      break;
    case MP4::Item::Type::Stem:
      return "";
    default:
      break;
    }
    if(values != data_count)
      return "has " + std::to_string(data_count) + " values, of which TagLib keeps " + std::to_string(values);
    switch(item.type()) {
    case MP4::Item::Type::Int:
    case MP4::Item::Type::Byte:
    case MP4::Item::Type::UInt:
    case MP4::Item::Type::LongLong:
    case MP4::Item::Type::IntPair: {
      unsigned int raw_type = 0, rendered_type = 0;
      ByteVector raw = first_mp4_data(contents, &raw_type);
      ByteVector rendered =
          first_mp4_data(MP4::ItemFactory::instance()->renderItem(name, item).mid(8), &rendered_type);
      // data type 21 is a signed integer, 22 an unsigned one (TagLib writes 21); other types' bytes are compared as
      // they are
      bool typed = raw_type == 21 || raw_type == 22;
      bool same = item.type() == MP4::Item::Type::IntPair
                      ? raw.size() >= 6 && raw.mid(2, 4) == rendered.mid(2, 4)
                      : raw.size() <= 8 && rendered.size() <= 8 &&
                            be_integer(raw, raw_type == 21) == be_integer(rendered, typed && rendered_type == 21);
      if(!same)
        return "holds a number TagLib would write back as a different one";
      break;
    }
    default:
      break;
    }
    return "";
  }

  // the key TagLib keeps an item under: a free-form "----:mean:name", or a four-character Latin-1 atom name
  static String mp4_key(const std::string &name) {
    if(name.find('\0') != std::string::npos)
      throw py::value_error("an MP4 item name cannot contain a zero byte");
    if(name.rfind("----", 0) == 0) {
      size_t first = name.find(':');
      size_t second = first == std::string::npos ? first : name.find(':', first + 1);
      if(first != 4 || second == std::string::npos || second == first + 1 || second + 1 == name.size() ||
         name.find(':', second + 1) != std::string::npos)
        throw py::value_error("a free-form MP4 item is named \"----:mean:name\", with no other ':': " + name);
      return to_tl(name);
    }
    String key = to_tl(name);
    if(key.size() != 4 || std::any_of(key.begin(), key.end(), [](wchar_t c) { return c > 0xFF; }))
      throw py::value_error("an MP4 item name is four Latin-1 characters or \"----:mean:name\": " + name);
    return key;
  }

  static py::object mp4_value(const MP4::Item &item) {
    switch(item.type()) {
    case MP4::Item::Type::Bool:
      return py::bool_(item.toBool());
    case MP4::Item::Type::Int:
      return py::int_(item.toInt());
    case MP4::Item::Type::Byte:
      return py::int_(item.toByte());
    case MP4::Item::Type::UInt:
      return py::int_(item.toUInt());
    case MP4::Item::Type::LongLong:
      return py::int_(item.toLongLong());
    case MP4::Item::Type::IntPair:
      return py::make_tuple(item.toIntPair().first, item.toIntPair().second);
    case MP4::Item::Type::StringList:
      return to_py(item.toStringList());
    case MP4::Item::Type::ByteVectorList: {
      py::list out;
      for(const auto &v : item.toByteVectorList())
        out.append(to_py(v));
      return out;
    }
    case MP4::Item::Type::CoverArtList: {
      py::list out;
      for(const auto &c : item.toCoverArtList())
        out.append(py::make_tuple(static_cast<int>(c.format()), to_py(c.data())));
      return out;
    }
    case MP4::Item::Type::Stem:
      return to_py(item.toStem().data());
    default:
      return py::none();
    }
  }

  static long long checked_int(const py::handle &obj, long long lo, long long hi, const std::string &what) {
    if(py::isinstance<py::bool_>(obj) || !py::isinstance<py::int_>(obj))
      throw py::type_error(what + " takes an int");
    int overflow = 0;
    long long v = PyLong_AsLongLongAndOverflow(obj.ptr(), &overflow);
    if(overflow != 0 || (v == -1 && PyErr_Occurred())) {
      PyErr_Clear();
      throw py::value_error(what + " is out of range " + std::to_string(lo) + ".." + std::to_string(hi));
    }
    if(v < lo || v > hi)
      throw py::value_error(what + " is out of range " + std::to_string(lo) + ".." + std::to_string(hi));
    return v;
  }

  static StringList str_list(const py::object &value, const std::string &what) {
    if(!py::isinstance<py::list>(value))
      throw py::type_error(what + " takes a list of str");
    StringList out;
    for(auto v : value.cast<py::list>()) {
      if(!py::isinstance<py::str>(v))
        throw py::type_error(what + " takes a list of str");
      auto text = v.cast<std::string>();
      if(text.find('\0') != std::string::npos)
        throw py::value_error(what + " text cannot contain a zero byte");
      out.append(to_tl(text));
    }
    return out;
  }

  // A Python value as an MP4 item, of the kind TagLib writes for an item of that name and only within what it writes
  // back unchanged: TagLib picks how to write an item from its name, not from the value's type.
  static MP4::Item mp4_item(const std::string &name, const String &key, const py::object &value,
                            const MP4::Item &existing) {
    const std::string what = "MP4 item " + name;
    if(name.rfind("----", 0) == 0) {
      if(!py::isinstance<py::list>(value))
        throw py::type_error(what + " takes a list of str or a list of bytes");
      py::list l = value;
      if(py::isinstance<py::bytes>(l[0])) {
        ByteVectorList out;
        for(auto v : l) {
          if(!py::isinstance<py::bytes>(v))
            throw py::type_error(what + ": binary list items must all be bytes");
          out.append(to_tl_bytes(py::reinterpret_borrow<py::bytes>(v)));
        }
        MP4::Item item(out);
        // new values for binary data keep the data type it was stored with
        if(existing.isValid() && existing.type() == MP4::Item::Type::ByteVectorList)
          item.setAtomDataType(existing.atomDataType());
        return item;
      }
      return MP4::Item(str_list(value, what));
    }

    switch(Mp4Handlers::instance().type_for(key.data(String::Latin1))) {
    case Handler::IntPair:
    case Handler::IntPairNoTrailing: {
      if(!py::isinstance<py::tuple>(value) || PyTuple_GET_SIZE(value.ptr()) != 2)
        throw py::type_error(what + " takes a pair of ints");
      py::tuple t = value;
      int a = static_cast<int>(checked_int(t[0], SHRT_MIN, SHRT_MAX, what));
      int b = static_cast<int>(checked_int(t[1], SHRT_MIN, SHRT_MAX, what));
      return MP4::Item(a, b);
    }
    case Handler::Bool:
      if(!py::isinstance<py::bool_>(value))
        throw py::type_error(what + " takes a bool");
      return MP4::Item(value.cast<bool>());
    case Handler::Int:
      return MP4::Item(static_cast<int>(checked_int(value, SHRT_MIN, SHRT_MAX, what)));  // written as 16 bits
    case Handler::TextOrInt:
      if(py::isinstance<py::list>(value))
        return MP4::Item(str_list(value, what));
      return MP4::Item(static_cast<int>(checked_int(value, SHRT_MIN, SHRT_MAX, what)));
    case Handler::UInt:
      return MP4::Item(static_cast<unsigned int>(checked_int(value, 0, UINT_MAX, what)));
    case Handler::LongLong:
      return MP4::Item(checked_int(value, LLONG_MIN, LLONG_MAX, what));
    case Handler::Byte:
      return MP4::Item(static_cast<unsigned char>(checked_int(value, 0, UCHAR_MAX, what)));
    case Handler::Covr: {
      if(!py::isinstance<py::list>(value))
        throw py::type_error("covr takes a list of (format, bytes) tuples");
      MP4::CoverArtList covers;
      for(auto entry : value.cast<py::list>()) {
        if(!py::isinstance<py::tuple>(entry) || PyTuple_GET_SIZE(entry.ptr()) != 2)
          throw py::type_error("covr entries must be (format, bytes) tuples");
        py::tuple t = py::reinterpret_borrow<py::tuple>(entry);
        if(!py::isinstance<py::bytes>(t[1]))
          throw py::type_error("covr entries must be (format, bytes) tuples");
        long long fmt = checked_int(t[0], 0, 255, "a covr format");
        if(fmt != MP4::CoverArt::Unknown && fmt != MP4::CoverArt::GIF && fmt != MP4::CoverArt::JPEG &&
           fmt != MP4::CoverArt::PNG && fmt != MP4::CoverArt::BMP)
          throw py::value_error("a covr format is 0 (unknown), 12 (GIF), 13 (JPEG), 14 (PNG) or 27 (BMP)");
        covers.append(MP4::CoverArt(static_cast<MP4::CoverArt::Format>(fmt),
                                    to_tl_bytes(py::reinterpret_borrow<py::bytes>(t[1]))));
      }
      return MP4::Item(covers);
    }
    case Handler::Stem:
      if(!py::isinstance<py::bytes>(value))
        throw py::type_error(what + " takes bytes");
      return MP4::Item(MP4::Stem(to_tl_bytes(value.cast<py::bytes>())));
    case Handler::Gnre:
      throw py::value_error("TagLib reads gnre as \xc2\xa9gen; set \xc2\xa9gen to the genre's name instead");
    case Handler::TextImplicit:
    case Handler::Text:
      return MP4::Item(str_list(value, what));
    default:
      throw py::value_error("TagLib can't write an MP4 item named " + name);
    }
  }

  py::dict describe(ID3v2::Frame *frame) const {
    py::dict d;
    std::string id(frame->frameID().data(), frame->frameID().size());
    d["id"] = id;
    auto kept = factory_.originals.find(frame);
    if(kept != factory_.originals.end()) {
      d["data"] = to_py(kept->second.fields);
    } else {
      ByteVector rendered = frame->render();
      d["data"] = to_py(rendered.mid(frame->headerSize()));
    }
    if(auto *f = dynamic_cast<ID3v2::UserTextIdentificationFrame *>(frame)) {
      d["description"] = to_py(f->description());
      StringList fields = f->fieldList();
      if(!fields.isEmpty())
        fields.erase(fields.begin());
      d["text"] = to_py(fields);
    } else if(auto *f = dynamic_cast<ID3v2::TextIdentificationFrame *>(frame)) {
      d["text"] = to_py(f->fieldList());
    } else if(auto *f = dynamic_cast<ID3v2::CommentsFrame *>(frame)) {
      d["language"] = to_py(f->language());
      d["description"] = to_py(f->description());
      d["text"] = to_py(f->text());
    } else if(auto *f = dynamic_cast<ID3v2::UnsynchronizedLyricsFrame *>(frame)) {
      d["language"] = to_py(f->language());
      d["description"] = to_py(f->description());
      d["text"] = to_py(f->text());
    } else if(auto *f = dynamic_cast<ID3v2::GeneralEncapsulatedObjectFrame *>(frame)) {
      d["mime"] = to_py(f->mimeType());
      d["filename"] = to_py(f->fileName());
      d["description"] = to_py(f->description());
      d["object"] = to_py(f->object());
    } else if(auto *f = dynamic_cast<ID3v2::UniqueFileIdentifierFrame *>(frame)) {
      d["owner"] = to_py(f->owner());
      d["identifier"] = to_py(f->identifier());
    } else if(auto *f = dynamic_cast<ID3v2::UserUrlLinkFrame *>(frame)) {
      d["description"] = to_py(f->description());
      d["url"] = to_py(f->url());
    } else if(auto *f = dynamic_cast<ID3v2::UrlLinkFrame *>(frame)) {
      d["url"] = to_py(f->url());
    }
    return d;
  }

  py::object py_path_;  // the path as given, for OSError
  std::string display_, ext_;
  sys::Path real_path_;
  sys::Identity identity_;
  bool read_only_ = true;
  std::mutex mutex_;
  KeepingFactory factory_;  // before file_, which uses it, so it outlives it
  std::string format_;
  std::unique_ptr<CheckedStream> stream_;
  std::unique_ptr<TagLib::File> file_;
  MPEG::File *mpeg_ = nullptr;
  FLAC::File *flac_ = nullptr;
  MP4::File *mp4_ = nullptr;
  RIFF::WAV::File *wav_ = nullptr;
  RiffLayout riff_layout_;
  Ogg::File *ogg_ = nullptr;
  // Vorbis comments: an Ogg comment packet's prefix, or none for FLAC
  ByteVector comment_prefix_, comment_vendor_, comment_rest_;
  std::vector<Comment> comments_;
  ByteVector flac_comment_block_;  // as read, to tell whether a save has anything to write
  bool flac_has_comment_block_ = false;
  bool ogg_multiplexed_ = false;
  int length_ms_ = -1, bitrate_ = -1;          // the first Ogg stream's, when the file has others
  std::map<std::string, std::string> mp4_unsafe_;  // items TagLib can't write back, and why
  // during a save: the ID3v2 tag's frames before keep_original_frames(), and those it replaced
  std::vector<ID3v2::Frame *> frames_before_save_;
  std::vector<std::unique_ptr<ID3v2::Frame>> replaced_frames_;
};

}  // namespace

PYBIND11_MODULE(taglib_pybind, m) {
  m.doc() = "TagLib's ID3v2 frames, MP4 items and Vorbis comments, read and written as they are stored";
  m.attr("TAGLIB_VERSION") = std::to_string(TAGLIB_MAJOR_VERSION) + "." + std::to_string(TAGLIB_MINOR_VERSION) +
                             "." + std::to_string(TAGLIB_PATCH_VERSION);
  py::register_exception<Error>(m, "Error", PyExc_ValueError);
  m.def(
      "id3v1_genre", [](int index) { return to_py(ID3v1::genre(index)); }, py::arg("index"),
      "The name of ID3v1 genre number `index` (old tags refer to genres by number), or \"\" for none");
  py::class_<AudioFile>(m, "File")
      .def(py::init<const py::object &, const std::string &>(), py::arg("path"), py::arg("ext") = "")
      .def("close", &AudioFile::close)
      .def_property_readonly("closed", &AudioFile::closed)
      .def("__enter__", [](py::object self) {
        self.cast<AudioFile &>().read_only();  // verify still open
        return self;
      })
      .def("__exit__", [](AudioFile &self, py::object, py::object, py::object) { self.close(); })
      .def_property_readonly("format", &AudioFile::format)
      .def_property_readonly("read_only", &AudioFile::read_only)
      .def_property_readonly("length", &AudioFile::length)
      .def_property_readonly("bitrate", &AudioFile::bitrate)
      .def_property_readonly("sample_rate", &AudioFile::sample_rate)
      .def_property_readonly("channels", &AudioFile::channels)
      .def_property_readonly("flac_md5", &AudioFile::flac_md5)
      .def_property_readonly("has_id3v2", &AudioFile::has_id3v2)
      .def_property_readonly("id3v2_version", &AudioFile::id3v2_version)
      .def("id3v2_frames", &AudioFile::id3v2_frames)
      .def("id3v2_remove", &AudioFile::id3v2_remove, py::arg("positions"))
      .def("id3v2_add", &AudioFile::id3v2_add, py::arg("frame_id"), py::arg("fields"))
      .def("mp4_items", &AudioFile::mp4_items)
      .def("mp4_set", &AudioFile::mp4_set, py::arg("name"), py::arg("value"))
      .def("mp4_remove", &AudioFile::mp4_remove, py::arg("name"))
      .def("xiph_fields", &AudioFile::xiph_fields)
      .def("xiph_set", &AudioFile::xiph_set, py::arg("name"), py::arg("values"))
      .def("xiph_remove", &AudioFile::xiph_remove, py::arg("name"))
      .def("save", &AudioFile::save, py::arg("id3v2_version") = 4);
}
