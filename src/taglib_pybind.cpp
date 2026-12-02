// taglib_pybind: a Python binding to TagLib's tags as they are stored. ID3v2 frames, MP4 items and Vorbis comments
// are read and written as such, without TagLib's format-neutral property names, so the caller decides which field
// goes where. Frames are added as their ID3v2.4 bytes, which TagLib parses into its own frame classes, so a tag saved
// as ID3v2.3 still has its text encodings and date frames converted by TagLib.
//
// ID3v2 frames the caller doesn't change are written back as they were read, as other tag editors do: TagLib renders
// every frame again from what it parsed, which changes some other apps' frames (Traktor keeps binary data in TXXX
// frames; a genre starting with "(" reads as ID3v1 numbers). It also keeps the frames ID3v2.4 retired (TSIZ, RVAD,
// EQUA, TRDA) in a tag saved as ID3v2.3, which TagLib drops.
//
// Ogg Vorbis and Opus comments are read and written here from the comment packet TagLib's Ogg layer gives, byte for
// byte: TagLib's own XiphComment upper-cases every field name and ends a value at its first zero byte, which would
// change other apps' fields (Serato pads its Ogg cue data with zero bytes) whenever a file is saved.
#include <pybind11/pybind11.h>
#include <pybind11/stl.h>

#include <algorithm>
#include <array>
#include <cctype>
#include <cerrno>
#include <climits>
#include <cstdint>
#include <map>
#include <memory>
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
#include <id3v2framefactory.h>
#include <id3v2header.h>
#include <id3v2synchdata.h>
#include <id3v2tag.h>
#include <mp4coverart.h>
#include <mp4file.h>
#include <mp4tag.h>
#include <mpegfile.h>
#include <oggfile.h>
#include <opusfile.h>
#include <ownershipframe.h>
#include <synchronizedlyricsframe.h>
#include <taglib.h>
#include <textidentificationframe.h>
#include <tfilestream.h>
#include <uniquefileidentifierframe.h>
#include <unknownframe.h>
#include <unsynchronizedlyricsframe.h>
#include <urllinkframe.h>
#include <vorbisfile.h>
#include <wavfile.h>
#include <xiphcomment.h>

namespace py = pybind11;
using namespace TagLib;

namespace {

constexpr std::array<const char *, 4> RETIRED_IN_V24 = {"TSIZ", "RVAD", "EQUA", "TRDA"};  // TIME and TDAT merge into TDRC
constexpr std::array<const char *, 4> DOWNGRADE_TEXT_FRAMES = {"TDOR", "TDRC", "TIPL", "TMCL"};
constexpr std::array<const char *, 3> MP4_BYTE_ATOMS = {"stik", "rtng", "akID"};
constexpr std::array<const char *, 6> MP4_UINT_ATOMS = {"tvsn", "tves", "sfID", "atID", "geID", "cmID"};
constexpr std::array<const char *, 2> MP4_LONGLONG_ATOMS = {"cnID", "plID"};
constexpr unsigned int MAX_ID3V2_FRAME_SIZE = (1u << 28) - 1;  // 28-bit synchsafe integer max

template <size_t N>
bool matches_id(const ByteVector &id, const std::array<const char *, N> &ids) {
  return std::any_of(ids.begin(), ids.end(), [&](const char *candidate) { return id == ByteVector(candidate, 4); });
}

template <size_t N>
bool matches_atom(const std::string &name, const std::array<const char *, N> &atoms) {
  return std::any_of(atoms.begin(), atoms.end(), [&](const char *candidate) { return name == candidate; });
}

// ID3v2.4 bytes for a frame: its ID, synchsafe size, zero flags, then its fields
ByteVector frame_bytes(const ByteVector &frame_id, const ByteVector &fields) {
  return frame_id + ID3v2::SynchData::fromUInt(fields.size()) + ByteVector(2, '\0') + fields;
}

// True when `frame` carries a leading ID3v2 text-encoding byte that uses an ID3v2.4-only encoding (UTF-16BE or UTF-8)
bool has_v24_only_encoding(const ID3v2::Frame *frame, const ByteVector &fields) {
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

struct OriginalFrame {
  ByteVector fields;
  unsigned int version;
};

struct OggComment {
  ByteVector key;
  ByteVector value;
  bool has_equals = true;
};

// TagLib's frame factory, noting the frames it would write back differently from how they were read
class KeepingFactory : public ID3v2::FrameFactory {
public:
  using ID3v2::FrameFactory::createFrame;
  mutable std::map<const ID3v2::Frame *, OriginalFrame> originals;

  ID3v2::Frame *createFrame(const ByteVector &data, ID3v2::Frame::Header *header,
                            const ID3v2::Header *tagHeader) const override {
    ByteVector frame_id = header->frameID();
    ID3v2::Frame *frame = ID3v2::FrameFactory::createFrame(data, header, tagHeader);
    unsigned int version = tagHeader->majorVersion();
    // frames TagLib renamed from ID3v2.2 and 2.3 IDs are converted back by TagLib itself; encoded frames are left
    // to TagLib
    bool renamed = version < 3 || (version == 3 && (frame_id == "TDRC" || frame_id == "TDOR" || frame_id == "TIPL"));
    if(!frame || renamed || header->compression() || header->encryption() || header->unsynchronisation() ||
       header->dataLengthIndicator() || tagHeader->unsynchronisation())
      return frame;
    unsigned int size = header->frameSize();
    unsigned int header_size = header->size();
    // size == 0 frames are discarded and deleted by ID3v2::Tag::parse(); never record a pointer to them
    if(size == 0 || header_size > data.size() || size > data.size() - header_size)
      return frame;
    ByteVector fields = data.mid(header_size, size);
    ByteVector rendered = frame->render();
    header->setFrameSize(size);  // render() sets it to the rendered size; the tag's parser steps on by it
    if(rendered.mid(frame->headerSize()) != fields)
      originals[frame] = {fields, version};
    return frame;
  }
};

py::str to_py(const String &s) { return py::str(s.to8Bit(true)); }
py::bytes to_py(const ByteVector &v) { return py::bytes(v.data(), v.size()); }
String to_tl(const std::string &s) { return String(s, String::UTF8); }
ByteVector to_tl_bytes(const py::bytes &b) {
  std::string s = b;
  return ByteVector(s.data(), static_cast<unsigned int>(s.size()));
}

py::list to_py(const StringList &l) {
  py::list out;
  for(const auto &s : l)
    out.append(to_py(s));
  return out;
}

std::string fspath_to_utf8(const py::object &path_obj) {
  py::object fs = py::module_::import("os").attr("fspath")(path_obj);
  if(!py::isinstance<py::str>(fs))
    throw py::type_error("path must be a str or os.PathLike[str]");
  return fs.cast<std::string>();
}

std::string extract_extension(const std::string &path, const std::string &ext_override) {
  std::string ext = ext_override;
  if(ext.empty()) {
    size_t slash = path.find_last_of("/\\");
    size_t name_start = slash == std::string::npos ? 0 : slash + 1;
    size_t dot = path.find_last_of('.');
    if(dot != std::string::npos && dot > name_start)
      ext = path.substr(dot);
  }
  for(auto &c : ext)
    c = static_cast<char>(std::tolower(static_cast<unsigned char>(c)));
  return ext;
}

struct Error : std::runtime_error {
  using std::runtime_error::runtime_error;
};

class AudioFile {
public:
  // `ext` (".mp3", ...) names the format when the file's own extension doesn't, as for a file still being written
  AudioFile(const py::object &path_obj, const std::string &ext_override) : path_(fspath_to_utf8(path_obj)) {
#ifdef _WIN32
    wide_path_ = py::str(path_).cast<std::wstring>();
#endif
    // Python's own open() first, so a missing, directory, or unreadable path raises FileNotFoundError,
    // IsADirectoryError, PermissionError, ...
    py::module_::import("io").attr("open")(path_, "rb").attr("close")();
    ext_ = extract_extension(path_, ext_override);
    open();
  }

  void close() {
    ogg_comments_.clear();
    ogg_prefix_.clear();
    ogg_vendor_.clear();
    ogg_rest_.clear();
    factory_.originals.clear();
    mpeg_ = nullptr;
    flac_ = nullptr;
    mp4_ = nullptr;
    wav_ = nullptr;
    xiph_ = nullptr;
    ogg_ = nullptr;
    file_.reset();
    stream_.reset();
  }

  bool closed() const { return !file_; }

  std::string format() const { return format_; }

  bool read_only() const {
    ensure_open();
    return file_->readOnly();
  }

  double length() const {
    ensure_open();
    auto *p = file_->audioProperties();
    return p ? p->lengthInMilliseconds() / 1000.0 : 0.0;
  }
  int bitrate() const {
    ensure_open();
    auto *p = file_->audioProperties();
    return p ? p->bitrate() : 0;
  }
  int sample_rate() const {
    ensure_open();
    auto *p = file_->audioProperties();
    return p ? p->sampleRate() : 0;
  }
  int channels() const {
    ensure_open();
    auto *p = file_->audioProperties();
    return p ? p->channels() : 0;
  }

  // the MD5 of the decoded audio a FLAC file's STREAMINFO carries; None if the encoder left it blank
  py::object flac_md5() const {
    ensure_open();
    if(!flac_ || !flac_->audioProperties())
      return py::none();
    ByteVector sig = flac_->audioProperties()->signature();
    if(sig.size() != 16 || sig == ByteVector(16, '\0'))
      return py::none();
    return to_py(sig);
  }

  // ---------- ID3v2 (MP3, AAC, WAV) ----------
  bool has_id3v2() const {
    ensure_open();
    if(mpeg_)
      return mpeg_->hasID3v2Tag();
    if(wav_)
      return wav_->hasID3v2Tag();
    return false;
  }

  // the version the tag was read as (2, 3 or 4), or None without one
  py::object id3v2_version() const {
    if(!has_id3v2())
      return py::none();
    return py::int_(id3()->header()->majorVersion());
  }

  py::list id3v2_frames() const {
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

  // add a frame given as its ID and the bytes of its fields in ID3v2.4 form
  void id3v2_add(const std::string &frame_id, const py::bytes &fields) {
    ensure_open();
    ID3v2::Tag *tag = id3(true);
    if(frame_id.size() != 4)
      throw py::value_error("a frame ID has four characters: " + frame_id);
    ByteVector data = to_tl_bytes(fields);
    if(data.isEmpty())
      throw py::value_error("ID3v2 frame fields cannot be empty");
    if(data.size() > MAX_ID3V2_FRAME_SIZE)
      throw py::value_error("ID3v2 frame exceeds the 256 MiB synchsafe limit");
    ByteVector raw = frame_bytes(ByteVector(frame_id.data(), 4), data);
    ID3v2::Header header;
    header.setMajorVersion(4);
    std::unique_ptr<ID3v2::Frame> frame(ID3v2::FrameFactory::instance()->createFrame(raw, &header));
    if(!frame)
      throw py::value_error("TagLib couldn't make a " + frame_id + " frame from those bytes");
    tag->addFrame(frame.release());
  }

  // ---------- MP4 ----------
  py::dict mp4_items() const {
    ensure_open();
    py::dict out;
    if(!mp4_)
      return out;
    for(const auto &[key, item] : mp4_->tag()->itemMap())
      out[to_py(key)] = mp4_value(item);
    return out;
  }
  void mp4_set(const std::string &name, const py::object &value) {
    ensure_open();
    need(mp4_, "MP4");
    mp4_->tag()->setItem(to_tl(name), mp4_item(name, value));
  }
  void mp4_remove(const std::string &name) {
    ensure_open();
    need(mp4_, "MP4");
    mp4_->tag()->removeItem(to_tl(name));
  }

  // ---------- Vorbis comments (FLAC, Ogg Vorbis, Opus) ----------
  // [(name, value)] in the file's order. A FLAC file's names come back upper-cased (TagLib keeps them so); an Ogg
  // file's as they are written.
  py::list xiph_fields() const {
    ensure_open();
    py::list out;
    if(ogg_) {
      for(const auto &c : ogg_comments_)
        out.append(py::make_tuple(decode(c.key), decode(c.value)));
    } else if(xiph_) {
      for(const auto &[key, values] : xiph_->fieldListMap())
        for(const auto &v : values)
          out.append(py::make_tuple(to_py(key), to_py(v)));
    }
    return out;
  }

  // Replace every field named `name` (ignoring case) with `values`, added at the end as other tag editors do
  void xiph_set(const std::string &name, const std::vector<std::string> &values) {
    xiph_remove(name);
    for(const auto &v : values) {
      if(ogg_)
        ogg_comments_.push_back({ByteVector(name.data(), static_cast<unsigned int>(name.size())),
                                 ByteVector(v.data(), static_cast<unsigned int>(v.size())), true});
      else
        xiph_->addField(to_tl(name), to_tl(v), false);
    }
  }

  void xiph_remove(const std::string &name) {
    ensure_open();
    if(!ogg_ && !xiph_)
      throw Error(format_ + " files have no Vorbis comments");
    if(!valid_name(name))
      throw py::value_error("a Vorbis comment name is 1 or more ASCII 0x20..0x7D characters without '=': " + name);
    if(!ogg_) {
      xiph_->removeFields(to_tl(name));
      return;
    }
    ByteVector upper = upper_ascii(ByteVector(name.data(), static_cast<unsigned int>(name.size())));
    std::vector<OggComment> kept;
    kept.reserve(ogg_comments_.size());
    for(auto &c : ogg_comments_)
      if(!c.has_equals || upper_ascii(c.key) != upper)
        kept.push_back(std::move(c));
    ogg_comments_.swap(kept);
  }

  // Save the tags. An ID3v2 tag is saved as `id3v2_version` (3 or 4); other tags in the file are left as they are,
  // except an MP3's ID3v1 tag, which is updated from the ID3v2 tag, as other tag editors do.
  void save(int id3v2_version) {
    ensure_open();
    if(id3v2_version != 3 && id3v2_version != 4)
      throw py::value_error("ID3v2 version 3 or 4");
    if(read_only()) {
      errno = EACCES;
      PyErr_SetFromErrnoWithFilenameObject(PyExc_OSError, py::str(path_).ptr());
      throw py::error_already_set();
    }
    auto version = id3v2_version == 3 ? ID3v2::v3 : ID3v2::v4;
    bool ok;
    {
      py::gil_scoped_release release;
      if(mpeg_) {
        int tags = MPEG::File::ID3v2;
        if(mpeg_->hasID3v1Tag()) {
          // Duplicate to ID3v1 BEFORE keep_original_frames() turns typed frames into UnknownFrames
          // (UnknownFrame::toString() returns empty, which would wipe ID3v1 fields).
          TagLib::Tag::duplicate(mpeg_->ID3v2Tag(true), mpeg_->ID3v1Tag(), true);
          tags |= MPEG::File::ID3v1;
        }
        keep_original_frames(id3v2_version);
        ok = mpeg_->save(tags, TagLib::File::StripNone, version, TagLib::File::DoNotDuplicate);
      } else if(wav_) {
        keep_original_frames(id3v2_version);
        ok = wav_->save(RIFF::WAV::File::ID3v2, TagLib::File::StripNone, version);
      } else if(ogg_) {
        ogg_->setPacket(1, ogg_prefix_ + render_ogg_comments());
        ok = ogg_->Ogg::File::save();  // the Ogg layer's own save, which writes the packet as set
      } else {
        ok = file_->save();
      }
    }
    if(!ok)
      throw Error("TagLib couldn't save " + path_);
    open();
  }

private:
  // (re)read the file: after saving too, so stdio buffers flush and in-memory state matches disk
  void open() {
    close();
    try {
#ifdef _WIN32
      stream_ = std::make_unique<FileStream>(FileName(wide_path_.c_str()));
#else
      stream_ = std::make_unique<FileStream>(path_.c_str());
#endif
      if(!stream_->isOpen())
        throw Error("TagLib couldn't open " + path_);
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
        ogg_prefix_ = ByteVector("\x03vorbis", 7);
        format_ = "OggVorbis";
      } else if(ext_ == ".opus") {
        ogg_ = new Ogg::Opus::File(stream_.get(), true, AudioProperties::Accurate);
        file_.reset(ogg_);
        ogg_prefix_ = ByteVector("OpusTags", 8);
        format_ = "OggOpus";
      } else if(ext_ == ".m4a" || ext_ == ".mp4") {
        mp4_ = new MP4::File(stream_.get(), true, AudioProperties::Accurate);
        file_.reset(mp4_);
        format_ = "MP4";
      } else if(ext_ == ".wav") {
        format_ = "WAVE";
        if(!RIFF::WAV::File::isSupported(stream_.get()))
          throw Error("not a valid WAVE file: " + path_);
        wav_ = new RIFF::WAV::File(stream_.get(), true, AudioProperties::Accurate, &factory_);
        file_.reset(wav_);
      } else {
        throw Error("not an audio format taglib_pybind reads: " + path_);
      }
      if(!file_->isValid())
        throw Error("not a valid " + format_ + " file: " + path_);
      if(mpeg_ && mpeg_->firstFrameOffset() < 0)  // TagLib takes any file as MPEG; one without a frame isn't audio
        throw Error("no " + format_ + " audio in " + path_);
      if(flac_)
        xiph_ = flac_->xiphComment(true);
      if(ogg_)
        read_ogg_comments();
    } catch(...) {
      close();
      throw;
    }
  }

  void ensure_open() const {
    if(!file_)
      throw py::value_error("I/O operation on closed file");
  }

  ID3v2::Tag *id3(bool create = false) const {
    if(mpeg_)
      return mpeg_->ID3v2Tag(create);
    if(wav_)
      return wav_->ID3v2Tag();
    throw Error(format_ + " files have no ID3v2 tag here");
  }

  // Put back the bytes of the frames TagLib would write differently, in their places, and keep the frames ID3v2.4
  // retired when the tag is saved as ID3v2.3
  void keep_original_frames(int target_version) {
    ID3v2::Tag *tag = id3();
    std::vector<ID3v2::Frame *> frames(tag->frameList().begin(), tag->frameList().end());
    std::vector<std::unique_ptr<ID3v2::Frame>> owned;
    std::vector<ID3v2::Frame *> out;
    out.reserve(frames.size());
    bool changed = false;

    for(auto *frame : frames) {
      ByteVector fid = frame->frameID();
      auto *unknown = dynamic_cast<ID3v2::UnknownFrame *>(frame);
      bool retired = target_version == 3 && unknown && matches_id(fid, RETIRED_IN_V24);
      auto kept = factory_.originals.find(frame);
      std::unique_ptr<ID3v2::Frame> replacement;

      if(kept != factory_.originals.end()) {
        const OriginalFrame &orig = kept->second;
        if(target_version == 3) {
          if(fid == "TCON") {
            // TagLib's downgradeFrames() drops UnknownFrame("TCON"); re-parsing via TextIdentificationFrame
            // directly bypasses FrameFactory::updateGenre() while still letting TagLib downgrade text encoding.
            replacement = std::make_unique<ID3v2::TextIdentificationFrame>(frame_bytes(fid, orig.fields));
          } else if(!matches_id(fid, DOWNGRADE_TEXT_FRAMES) &&
                    !(orig.version == 4 && has_v24_only_encoding(frame, orig.fields))) {
            replacement = std::make_unique<ID3v2::UnknownFrame>(frame_bytes(fid, orig.fields));
          }
        } else {
          replacement = std::make_unique<ID3v2::UnknownFrame>(frame_bytes(fid, orig.fields));
        }
      } else if(retired) {
        replacement = std::make_unique<ID3v2::UnknownFrame>(frame_bytes(fid, unknown->data()));
      }

      if(replacement) {
        out.push_back(replacement.get());
        owned.push_back(std::move(replacement));
        changed = true;
      } else {
        out.push_back(frame);
      }
    }
    if(!changed)
      return;
    for(auto *frame : frames)
      tag->removeFrame(frame, false);
    for(auto &r : owned)
      r.release();
    for(size_t i = 0; i < frames.size(); i++) {
      tag->addFrame(out[i]);
      if(out[i] != frames[i])
        delete frames[i];
    }
    factory_.originals.clear();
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

  // the comment packet: vendor string, then each "NAME=value" with its length; anything after (Vorbis's framing
  // bit, Opus padding) is kept as it is
  void read_ogg_comments() {
    ByteVector packet = ogg_->packet(1);
    if(!packet.startsWith(ogg_prefix_))
      throw Error("no comment packet where Ogg puts it: " + path_);
    unsigned int at = ogg_prefix_.size();
    auto take = [&](unsigned int n) {
      if(n > packet.size() - at)
        throw Error("the comment packet is cut short: " + path_);
      ByteVector out = packet.mid(at, n);
      at += n;
      return out;
    };
    ogg_vendor_ = take(take(4).toUInt(false));
    unsigned int count = take(4).toUInt(false);
    if(count > (packet.size() - at) / 4)
      throw Error("the comment packet is cut short: " + path_);
    ogg_comments_.reserve(count);
    for(unsigned int i = 0; i < count; i++) {
      ByteVector entry = take(take(4).toUInt(false));
      int eq = entry.find('=');
      if(eq < 0)
        ogg_comments_.push_back({entry, ByteVector(), false});  // not a comment: kept verbatim without '='
      else
        ogg_comments_.push_back({entry.mid(0, eq), entry.mid(eq + 1), true});
    }
    ogg_rest_ = packet.mid(at);
  }

  ByteVector render_ogg_comments() const {
    ByteVector v = ByteVector::fromUInt(ogg_vendor_.size(), false) + ogg_vendor_;
    v.append(ByteVector::fromUInt(static_cast<unsigned int>(ogg_comments_.size()), false));
    for(const auto &c : ogg_comments_) {
      ByteVector entry = c.key;
      if(c.has_equals) {
        entry.append('=');
        entry.append(c.value);
      }
      v.append(ByteVector::fromUInt(entry.size(), false));
      v.append(entry);
    }
    v.append(ogg_rest_);
    return v;
  }

  template <typename T>
  void need(T *p, const std::string &what) const {
    if(!p)
      throw Error(format_ + " files have no " + what + " tags");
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
    default:
      return py::none();
    }
  }

  static long long checked_int(const py::handle &obj) {
    if(py::isinstance<py::bool_>(obj) || !py::isinstance<py::int_>(obj))
      throw py::type_error("expected int");
    int overflow = 0;
    long long v = PyLong_AsLongLongAndOverflow(obj.ptr(), &overflow);
    if(overflow != 0 || (v == -1 && PyErr_Occurred())) {
      PyErr_Clear();
      throw py::value_error("integer out of range for MP4 item");
    }
    return v;
  }

  // a Python value as an MP4 item: [str] text, [bytes] binary data, [(fmt, bytes)] cover art, int, (int, int) or bool
  static MP4::Item mp4_item(const std::string &name, const py::object &value) {
    if(py::isinstance<py::bool_>(value))
      return MP4::Item(value.cast<bool>());
    if(py::isinstance<py::int_>(value)) {
      long long v = checked_int(value);
      if(matches_atom(name, MP4_BYTE_ATOMS)) {
        if(v < 0 || v > UCHAR_MAX)
          throw py::value_error("MP4 byte item " + name + " must be in 0..255");
        return MP4::Item(static_cast<unsigned char>(v));
      }
      if(matches_atom(name, MP4_UINT_ATOMS)) {
        if(v < 0 || v > static_cast<long long>(UINT_MAX))
          throw py::value_error("MP4 unsigned int item " + name + " out of range");
        return MP4::Item(static_cast<unsigned int>(v));
      }
      if(matches_atom(name, MP4_LONGLONG_ATOMS))
        return MP4::Item(v);
      if(v < INT_MIN || v > INT_MAX)
        throw py::value_error("MP4 int item " + name + " out of range");
      return MP4::Item(static_cast<int>(v));
    }
    if(py::isinstance<py::tuple>(value)) {
      py::tuple t = value;
      if(t.size() != 2)
        throw py::type_error("an MP4 int-pair item must be a 2-tuple of ints");
      long long a = checked_int(t[0]);
      long long b = checked_int(t[1]);
      if(a < INT_MIN || a > INT_MAX || b < INT_MIN || b > INT_MAX)
        throw py::value_error("MP4 int-pair values out of range");
      return MP4::Item(static_cast<int>(a), static_cast<int>(b));
    }
    if(py::isinstance<py::list>(value)) {
      py::list l = value;
      if(name == "covr") {
        MP4::CoverArtList covers;
        for(auto entry : l) {
          if(!py::isinstance<py::tuple>(entry))
            throw py::type_error("covr entries must be (format, bytes) tuples");
          py::tuple t = py::reinterpret_borrow<py::tuple>(entry);
          if(t.size() != 2 || !py::isinstance<py::bytes>(t[1]))
            throw py::type_error("covr entries must be (format, bytes) tuples");
          long long fmt = checked_int(t[0]);
          if(fmt < 0 || fmt > 255)
            throw py::value_error("invalid cover art format");
          covers.append(MP4::CoverArt(static_cast<MP4::CoverArt::Format>(fmt),
                                      to_tl_bytes(py::reinterpret_borrow<py::bytes>(t[1]))));
        }
        return MP4::Item(covers);
      }
      if(!l.empty() && py::isinstance<py::bytes>(l[0])) {
        ByteVectorList out;
        for(auto v : l) {
          if(!py::isinstance<py::bytes>(v))
            throw py::type_error("MP4 binary list items must all be bytes");
          out.append(to_tl_bytes(py::reinterpret_borrow<py::bytes>(v)));
        }
        return MP4::Item(out);
      }
      StringList out;
      for(auto v : l) {
        if(!py::isinstance<py::str>(v))
          throw py::type_error("MP4 text list items must all be str");
        out.append(to_tl(v.cast<std::string>()));
      }
      return MP4::Item(out);
    }
    throw py::type_error("an MP4 item is a list of str, bytes, or (format, bytes), an int, a pair of ints, or a bool");
  }

  std::string path_, ext_;
#ifdef _WIN32
  std::wstring wide_path_;
#endif
  KeepingFactory factory_;  // before file_, which uses it, so it outlives it
  std::string format_;
  std::unique_ptr<FileStream> stream_;
  std::unique_ptr<TagLib::File> file_;
  MPEG::File *mpeg_ = nullptr;
  FLAC::File *flac_ = nullptr;
  MP4::File *mp4_ = nullptr;
  RIFF::WAV::File *wav_ = nullptr;
  Ogg::XiphComment *xiph_ = nullptr;
  Ogg::File *ogg_ = nullptr;
  ByteVector ogg_prefix_, ogg_vendor_, ogg_rest_;
  std::vector<OggComment> ogg_comments_;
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
