"""
Windows Clipboard Monitoring

Uses pywin32 to monitor the Windows clipboard for:
- File copies (CF_HDROP) - files from Explorer
- Image data (CF_DIB/CF_DIBV5/PNG) - screenshots, copied images

When files or images are copied, this module detects it and triggers a callback.
"""
import os
import io
import time
import logging
import threading
import tempfile
import hashlib
import struct
from contextlib import contextmanager
from typing import Optional, Callable, List, Tuple
from pathlib import Path
from datetime import datetime

# Windows-specific imports
try:
    import win32clipboard
    import win32con
    import win32api
    import win32gui
    import pythoncom
    from ctypes import windll, create_unicode_buffer, sizeof, byref
    from ctypes.wintypes import UINT
    HAS_WIN32 = True
except ImportError:
    HAS_WIN32 = False
    print("WARNING: pywin32 not installed. Run: pip install pywin32")

# For image handling
try:
    from PIL import Image
    HAS_PIL = True
except ImportError:
    HAS_PIL = False
    print("WARNING: Pillow not installed. Image clipboard support disabled. Run: pip install Pillow")

logger = logging.getLogger(__name__)

# Clipboard formats
CF_HDROP = 15  # File list format
CF_DIB = 8     # Device Independent Bitmap
CF_DIBV5 = 17  # DIB v5 (with alpha)

# BITMAPINFOHEADER biCompression values that put channel masks after the header
BI_BITFIELDS = 3
BI_ALPHABITFIELDS = 6


def _get_clipboard_sequence_number() -> Optional[int]:
    """
    Read the Windows clipboard sequence number.

    Unlike OpenClipboard(), GetClipboardSequenceNumber() takes no clipboard lock,
    so it is cheap enough to call on every poll. The value is bumped by the OS
    every time any process changes the clipboard contents.

    Returns:
        Current sequence number, or None if it could not be read. The API returns
        0 on failure (for example without WINSTA_ACCESSCLIPBOARD access), in which
        case callers should fall back to inspecting the clipboard directly.
    """
    if not HAS_WIN32:
        return None

    try:
        get_sequence = windll.user32.GetClipboardSequenceNumber
        get_sequence.argtypes = []
        get_sequence.restype = UINT
        return get_sequence() or None
    except Exception as e:
        logger.debug(f"Could not read clipboard sequence number: {e}")
        return None


# How long a received item waits for an app that is holding the clipboard.
WRITE_WAIT = 2.0

# Keeps the monitor thread from closing the clipboard while a received item is
# being written: Windows only tells openers apart by window, and both use one.
_clipboard_mutex = threading.Lock()


@contextmanager
def _open_clipboard(wait: float = 0.0):
    """Hold the clipboard open, retrying for `wait` seconds while another app has it.

    Every other application is locked out of copy and paste for the duration, so
    only move data in or out here: no network, no image conversion.
    """
    with _clipboard_mutex:
        deadline = time.monotonic() + wait
        while True:
            try:
                # Without a window, Windows lets this succeed while another
                # windowless program has it open, and closing then cuts it off.
                win32clipboard.OpenClipboard(win32gui.GetDesktopWindow())
                break
            except Exception:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.02)
        try:
            yield
        finally:
            win32clipboard.CloseClipboard()


def _register_png_format() -> Optional[int]:
    """
    Register the "PNG" clipboard format.

    Returns:
        The registered format id, or None if it could not be registered.
    """
    try:
        with _open_clipboard():
            return win32clipboard.RegisterClipboardFormat("PNG") or None
    except Exception as e:
        logger.debug(f"Could not register PNG clipboard format: {e}")
        return None


class WindowsClipboardMonitor:
    """
    Monitor Windows clipboard for file copies, images, and text

    Supports:
    - Files (CF_HDROP) - from Explorer
    - Images (CF_DIB, CF_DIBV5, PNG) - screenshots, copied images
    - Text (CF_UNICODETEXT) - copied text

    Uses polling (checking clipboard periodically) rather than
    clipboard viewer chain, which is more reliable and simpler.
    """

    def __init__(self,
                 on_files_copied: Optional[Callable[[List[Path]], None]] = None,
                 on_text_copied: Optional[Callable[[str], None]] = None,
                 poll_interval: float = 0.3,
                 temp_dir: Path = None,
                 sync_text: bool = True,
                 sync_files: bool = True,
                 sync_images: bool = True):
        """
        Initialize clipboard monitor

        Args:
            on_files_copied: Callback when files/images are copied to clipboard
            on_text_copied: Callback when text is copied to clipboard
            poll_interval: Seconds between clipboard checks
            temp_dir: Directory to save temporary image files
            sync_text: Whether to sync text clipboard
            sync_files: Whether to sync files
            sync_images: Whether to sync images
        """
        if not HAS_WIN32:
            raise RuntimeError("pywin32 is required for Windows clipboard monitoring")

        self.on_files_copied = on_files_copied
        self.on_text_copied = on_text_copied
        self.poll_interval = poll_interval
        self.temp_dir = temp_dir or Path(tempfile.gettempdir()) / 'clipboard-sync'
        self.temp_dir.mkdir(parents=True, exist_ok=True)

        # Feature toggles
        self.sync_text = sync_text
        self.sync_files = sync_files
        self.sync_images = sync_images

        self._running = False
        self._monitor_thread: Optional[threading.Thread] = None
        # File lists and image data are hashed differently, so they need separate
        # slots. Sharing one field made a received image echo back to the peer:
        # set_clipboard_files() stored the file-list hash, then the image branch
        # compared the image-data hash against it and never matched.
        self._last_file_hash: Optional[str] = None
        self._last_image_hash: Optional[str] = None
        self._last_text_hash: Optional[str] = None
        self._last_change_count: Optional[int] = None
        self._lock = threading.Lock()

        # Track files/text we've received to avoid loops
        self._received_files: set = set()
        self._received_files_lock = threading.Lock()
        self._received_text_hash: Optional[str] = None
        self._received_text_lock = threading.Lock()

        # Register PNG clipboard format (per instance, not a mutated module global)
        self._cf_png: Optional[int] = _register_png_format()

    def start(self):
        """Start monitoring the clipboard"""
        if self._running:
            return

        # Seed the sequence number so whatever was already on the clipboard before
        # we started is not broadcast to the peer (same as the macOS monitor).
        self._last_change_count = _get_clipboard_sequence_number()

        self._running = True
        self._monitor_thread = threading.Thread(target=self._monitor_loop, daemon=True)
        self._monitor_thread.start()
        logger.info("Windows clipboard monitor started (files + images)")
    
    def stop(self):
        """Stop monitoring the clipboard"""
        self._running = False
        if self._monitor_thread:
            self._monitor_thread.join(timeout=2)
        logger.info("Windows clipboard monitor stopped")
    
    def _monitor_loop(self):
        """Main monitoring loop"""
        # Initialize COM for this thread
        pythoncom.CoInitialize()
        
        try:
            while self._running:
                try:
                    self._check_clipboard()
                except Exception as e:
                    logger.debug(f"Clipboard check error: {e}")
                
                time.sleep(self.poll_interval)
        finally:
            pythoncom.CoUninitialize()
    
    def _check_clipboard(self):
        """Check clipboard for file, image, or text changes"""
        # Lock-free change detection first. OpenClipboard() takes the *global*
        # clipboard lock, so taking it ~3x/second (just to ask which formats are
        # present) makes copy/paste intermittently fail in other applications.
        # The sequence number needs no lock, so only open when it actually moved.
        sequence = _get_clipboard_sequence_number()
        if sequence is not None:
            with self._lock:
                if sequence == self._last_change_count:
                    return

        deliver = None
        try:
            with _open_clipboard():
                # Consume the change only now that the open succeeded. Doing it
                # before would drop the copy for good whenever the source app is
                # still holding the clipboard - the exact contention this method
                # is trying to be a good citizen about. Doing it after reading
                # would instead let a handler that raises every time re-open the
                # clipboard on every poll.
                if sequence is not None:
                    with self._lock:
                        self._last_change_count = sequence

                # Priority: Files first, then images, then text
                if self.sync_files and win32clipboard.IsClipboardFormatAvailable(CF_HDROP):
                    deliver = self._handle_files()
                elif self.sync_images and HAS_PIL and (
                        win32clipboard.IsClipboardFormatAvailable(CF_DIB) or
                        win32clipboard.IsClipboardFormatAvailable(CF_DIBV5) or
                        (self._cf_png and
                         win32clipboard.IsClipboardFormatAvailable(self._cf_png))):
                    deliver = self._handle_image()
                elif self.sync_text and win32clipboard.IsClipboardFormatAvailable(win32con.CF_UNICODETEXT):
                    deliver = self._handle_text()

        except Exception as e:
            # Clipboard might be locked by another app
            logger.debug(f"Could not access clipboard: {e}")

        # Sending blocks until the peer answers, or for ~20 s if it is asleep.
        if deliver:
            deliver()

    # The _handle_* methods run with the clipboard open. They only read it, and
    # return the slow part for _check_clipboard() to run once it is closed.

    def _handle_files(self) -> Optional[Callable[[], None]]:
        """Read file clipboard data"""
        data = win32clipboard.GetClipboardData(CF_HDROP)
        
        if not data:
            return
        
        # data is a tuple of file paths
        file_paths = [Path(f) for f in data]
        
        # Create hash of file list to detect changes
        clipboard_hash = self._hash_file_list(file_paths)
        
        # Check if this is new
        with self._lock:
            if clipboard_hash == self._last_file_hash:
                return
            self._last_file_hash = clipboard_hash
        
        # Check if these are files we just received (avoid loops)
        with self._received_files_lock:
            if all(str(p).lower() in self._received_files for p in file_paths):
                logger.debug("Skipping received files to avoid loop")
                return
        
        # Filter to only existing files
        valid_files = [p for p in file_paths if p.exists()]
        
        if valid_files:
            logger.info(f"Detected {len(valid_files)} file(s) copied to clipboard")
            
            if self.on_files_copied:
                return lambda: self.on_files_copied(valid_files)
    
    def _handle_image(self) -> Optional[Callable[[], None]]:
        """Read image clipboard data (screenshots, copied images)"""
        if not HAS_PIL:
            return
        
        image_data = None
        image_format = None
        
        # Try PNG first (best quality, supports transparency)
        if self._cf_png and win32clipboard.IsClipboardFormatAvailable(self._cf_png):
            try:
                image_data = win32clipboard.GetClipboardData(self._cf_png)
                image_format = 'png'
            except Exception:
                pass

        # Fall back to DIB
        if not image_data and win32clipboard.IsClipboardFormatAvailable(CF_DIB):
            try:
                image_data = win32clipboard.GetClipboardData(CF_DIB)
                image_format = 'dib'
            except Exception:
                pass

        if not image_data:
            return

        # Create hash to detect changes
        data_hash = self._hash_image_data(image_data)

        with self._lock:
            if data_hash == self._last_image_hash:
                return
            self._last_image_hash = data_hash
        
        return lambda: self._send_image(image_data, image_format)

    def _send_image(self, image_data: bytes, image_format: str):
        """Save copied image data as a PNG file and hand it over for sending"""
        try:
            if image_format == 'png':
                img = Image.open(io.BytesIO(image_data))
            else:  # DIB
                img = self._dib_to_image(image_data)
            
            if img is None:
                return
            
            # Save to temp file. The name must be unique: large images are sent
            # by announcement and read back from disk when the peer pulls them,
            # so a second image reusing this path would serve the wrong bytes.
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            fd, path_str = tempfile.mkstemp(
                prefix=f"clipboard_image_{timestamp}_",
                suffix=".png",
                dir=self.temp_dir
            )
            os.close(fd)
            filepath = Path(path_str)

            img.save(filepath, 'PNG')

            logger.info(f"Detected image in clipboard, saved to {filepath.name}")
            
            # Track to avoid loops
            with self._received_files_lock:
                self._received_files.add(str(filepath).lower())
            
            if self.on_files_copied:
                self.on_files_copied([filepath])
                
        except Exception as e:
            logger.error(f"Failed to process clipboard image: {e}")
    
    @staticmethod
    def _dib_to_image(dib_data: bytes) -> Optional["Image.Image"]:
        """Convert CF_DIB data to a PIL image.

        A DIB is a BMP file minus its 14-byte file header, so prepending one
        lets Pillow's BMP decoder handle row order, BI_BITFIELDS masks, color
        tables and row padding. The only thing the header must get right is
        where the pixels start, which depends on what follows the info header.
        Pillow also reads 32-bit BI_RGB pixels as BGRX: the fourth byte of a
        plain CF_DIB is padding that most apps leave at 0, not real alpha.
        """
        try:
            header_size, = struct.unpack_from('<I', dib_data, 0)
            bit_count, compression = struct.unpack_from('<HI', dib_data, 14)
            colors_used, = struct.unpack_from('<I', dib_data, 32)

            # A 40-byte BITMAPINFOHEADER is followed by its channel masks;
            # V4/V5 headers carry the masks inside the header itself.
            masks_size = 0
            if header_size == 40 and compression == BI_BITFIELDS:
                masks_size = 12
            elif header_size == 40 and compression == BI_ALPHABITFIELDS:
                masks_size = 16

            if colors_used == 0 and bit_count <= 8:
                colors_used = 1 << bit_count

            pixel_offset = 14 + header_size + masks_size + colors_used * 4
            file_header = b'BM' + struct.pack('<IHHI', 14 + len(dib_data), 0, 0, pixel_offset)

            img = Image.open(io.BytesIO(file_header + dib_data))
            img.load()
            return img

        except Exception as e:
            logger.error(f"DIB conversion error: {e}")
            return None
    
    def _handle_text(self) -> Optional[Callable[[], None]]:
        """Read text clipboard data"""
        try:
            text = win32clipboard.GetClipboardData(win32con.CF_UNICODETEXT)
        except Exception:
            return

        if not text or not text.strip():
            return

        # Create hash to detect changes
        text_hash = hashlib.md5(text.encode('utf-8')).hexdigest()

        with self._lock:
            if text_hash == self._last_text_hash:
                return
            self._last_text_hash = text_hash

        # Check if this is text we just received (avoid loops)
        with self._received_text_lock:
            if text_hash == self._received_text_hash:
                logger.debug("Skipping received text to avoid loop")
                return

        logger.info(f"Detected text in clipboard ({len(text)} chars)")

        if self.on_text_copied:
            return lambda: self.on_text_copied(text)

    def _hash_file_list(self, file_paths: List[Path]) -> str:
        """Create a hash of file list for change detection"""
        content = '|'.join(sorted(str(p) for p in file_paths))
        return hashlib.md5(content.encode()).hexdigest()

    @staticmethod
    def _hash_image_data(image_data: bytes) -> str:
        """Hash the whole image for change detection.

        Only called after the clipboard sequence number changes, so hashing
        every byte costs little. A prefix is not enough: the first 4 KB of a
        DIB is the header plus the first rows, which two screenshots of the
        same window share (issue #32).
        """
        return hashlib.md5(image_data).hexdigest()

    def set_clipboard_text(self, text: str):
        """
        Set text in the clipboard

        Args:
            text: Text to put in clipboard
        """
        if not text:
            return

        # Track this text to avoid loops
        text_hash = hashlib.md5(text.encode('utf-8')).hexdigest()
        with self._received_text_lock:
            self._received_text_hash = text_hash

        # Update our hash to avoid re-sending
        with self._lock:
            self._last_text_hash = text_hash

        try:
            with _open_clipboard(WRITE_WAIT):
                win32clipboard.EmptyClipboard()
                win32clipboard.SetClipboardText(text, win32con.CF_UNICODETEXT)
                logger.info(f"Set text in clipboard ({len(text)} chars)")
        except Exception as e:
            logger.error(f"Failed to set clipboard text: {e}")

    def set_clipboard_files(self, file_paths: List[Path]):
        """
        Set files in the clipboard (for pasting)
        
        Args:
            file_paths: List of file paths to put in clipboard
        """
        if not file_paths:
            return
        
        # Track these files to avoid loops
        with self._received_files_lock:
            for p in file_paths:
                self._received_files.add(str(p).lower())
            
            # Clean old entries (keep last 100)
            if len(self._received_files) > 100:
                self._received_files = set(list(self._received_files)[-50:])
        
        # Update our hash to avoid re-sending
        with self._lock:
            self._last_file_hash = self._hash_file_list(file_paths)
        
        # Check if it's a single image file - put as image data too
        if len(file_paths) == 1 and HAS_PIL:
            ext = file_paths[0].suffix.lower()
            if ext in ('.png', '.jpg', '.jpeg', '.gif', '.bmp', '.webp'):
                self._set_clipboard_image_file(file_paths[0])
                return
        
        try:
            # Build DROPFILES structure for CF_HDROP
            file_list = '\0'.join(str(p) for p in file_paths) + '\0\0'
            
            import struct
            
            # Calculate offset (size of DROPFILES structure)
            dropfiles_size = 20  # 4 + 8 + 4 + 4 bytes
            
            # Build the structure
            dropfiles = struct.pack('IiiII', dropfiles_size, 0, 0, 0, 1)
            
            # Combine structure and file list (in Unicode)
            data = dropfiles + file_list.encode('utf-16-le')
            
            # Set clipboard
            with _open_clipboard(WRITE_WAIT):
                win32clipboard.EmptyClipboard()
                win32clipboard.SetClipboardData(CF_HDROP, data)
                logger.info(f"Set {len(file_paths)} file(s) in clipboard")
                
        except Exception as e:
            logger.error(f"Failed to set clipboard files: {e}")
    
    def _set_clipboard_image_file(self, image_path: Path):
        """Set an image file in clipboard as both file and image data"""
        try:
            img = Image.open(image_path)
            
            # Convert to BMP for clipboard (DIB)
            output = io.BytesIO()
            
            # Handle transparency - convert RGBA to RGB with white background
            if img.mode == 'RGBA':
                background = Image.new('RGB', img.size, (255, 255, 255))
                background.paste(img, mask=img.split()[3])
                img = background
            elif img.mode != 'RGB':
                img = img.convert('RGB')
            
            img.save(output, 'BMP')
            bmp_data = output.getvalue()
            
            # Skip BMP file header (14 bytes) to get DIB
            dib_data = bmp_data[14:]
            
            # Also prepare PNG data for apps that support it
            png_output = io.BytesIO()
            Image.open(image_path).save(png_output, 'PNG')
            png_data = png_output.getvalue()

            # Remember the hash of the image bytes we are about to publish, hashed
            # exactly the way _handle_image() will hash them when it reads them
            # back. Without this the next poll re-sends the image we just received
            # whenever sync_files is off and sync_images is on (issue #16).
            # This has to happen *before* the data hits the clipboard: the monitor
            # thread can poll in between, and would find an unrecognised image.
            with self._lock:
                self._last_image_hash = self._hash_image_data(
                    png_data if self._cf_png else dib_data
                )

            # Set clipboard with multiple formats
            with _open_clipboard(WRITE_WAIT):
                win32clipboard.EmptyClipboard()

                # Set DIB (most compatible)
                win32clipboard.SetClipboardData(CF_DIB, dib_data)

                # Set PNG (better quality)
                if self._cf_png:
                    win32clipboard.SetClipboardData(self._cf_png, png_data)

                # Windows may round the stored block up, so what a poll reads
                # back can be longer than what was written here.
                stored = win32clipboard.GetClipboardData(self._cf_png or CF_DIB)
                with self._lock:
                    self._last_image_hash = self._hash_image_data(stored)

                # Also set as file for file-based paste
                import struct
                dropfiles_size = 20
                file_list = str(image_path) + '\0\0'
                dropfiles = struct.pack('IiiII', dropfiles_size, 0, 0, 0, 1)
                hdrop_data = dropfiles + file_list.encode('utf-16-le')
                win32clipboard.SetClipboardData(CF_HDROP, hdrop_data)
                
                logger.info(f"Set image in clipboard: {image_path.name}")
                
        except Exception as e:
            logger.error(f"Failed to set clipboard image: {e}")
            # Fall back to file-only
            self._set_clipboard_files_only(file_paths=[image_path])
    
    def _set_clipboard_files_only(self, file_paths: List[Path]):
        """Set files in clipboard (without image conversion)"""
        try:
            import struct
            file_list = '\0'.join(str(p) for p in file_paths) + '\0\0'
            dropfiles_size = 20
            dropfiles = struct.pack('IiiII', dropfiles_size, 0, 0, 0, 1)
            data = dropfiles + file_list.encode('utf-16-le')
            
            with _open_clipboard(WRITE_WAIT):
                win32clipboard.EmptyClipboard()
                win32clipboard.SetClipboardData(CF_HDROP, data)
        except Exception as e:
            logger.error(f"Failed to set clipboard files: {e}")
    
    def clear_received_files(self):
        """Clear the received files tracking set"""
        with self._received_files_lock:
            self._received_files.clear()


def get_clipboard_files() -> List[Path]:
    """
    Get current files from clipboard
    
    Returns:
        List of file paths in clipboard, or empty list if no files
    """
    if not HAS_WIN32:
        return []
    
    try:
        with _open_clipboard():
            if not win32clipboard.IsClipboardFormatAvailable(CF_HDROP):
                return []
            
            data = win32clipboard.GetClipboardData(CF_HDROP)
            if data:
                return [Path(f) for f in data if Path(f).exists()]

            # CF_HDROP was advertised but held nothing usable. Return explicitly:
            # callers unpack this as a list, so falling off the end here (and
            # returning None) would give them a TypeError.
            return []
    except Exception as e:
        logger.debug(f"Could not get clipboard files: {e}")
    
    return []
