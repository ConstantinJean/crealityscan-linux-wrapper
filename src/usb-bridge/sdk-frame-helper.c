/* Single explicitly selected Pika GREY endpoint. Never scans /dev or resets
 * USB. Hardware mode requires --allow-hardware and verifies VID/PID via sysfs
 * before opening. Synthetic mode is a transport fixture and makes no device
 * syscalls.
 */
#define _GNU_SOURCE
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <linux/videodev2.h>
#include <poll.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <unistd.h>
#include <libyuv/convert.h>
#include <libyuv/convert_argb.h>
#include <libyuv/convert_from_argb.h>
#include <sys/wait.h>
#include <netinet/tcp.h>
#include <sys/file.h>
#include <sys/un.h>
#define MAX_BYTES (1920 * 1080 * 3)
struct shared_metadata {
  unsigned char scr[3][6];
  unsigned char have_scr[3];
};
static struct shared_metadata *shared_meta;
struct metadata_capture { int fd,streaming; void *maps[16]; size_t lengths[16]; unsigned count; int have_pending; uint32_t pending_sequence; unsigned pending_length; unsigned char pending[256]; };
struct capture {
  struct metadata_capture meta;
  int fd, streaming;
  unsigned ep;
  void *maps[16];
  size_t lengths[16];
  unsigned count;
  uint32_t sequence;
  unsigned frame_bytes;
  unsigned skipped_logged;
  int compressed;
  struct v4l2_format previous_format;
  struct v4l2_streamparm previous_rate;
  int have_format, have_rate;
};
static volatile sig_atomic_t stopping;
static int cleanup_failed;
static void stop_handler(int sig) { (void)sig; stopping = 1; }
static int xioctl(int fd, unsigned long req, void *arg) {
  int r;
  do {
    r = ioctl(fd, req, arg);
  } while (r < 0 && errno == EINTR);
  if (r < 0)
    fprintf(stderr, "V4L2 ioctl 0x%lx failed: errno=%d %s\n", req, errno, strerror(errno));
  return r;
}
static int all(int fd, void *data, size_t n, int sending) {
  char *p = data;
  while (n && !stopping) {
    ssize_t r = sending ? send(fd, p, n, MSG_NOSIGNAL) : recv(fd, p, n, 0);
    if (r < 0 && errno == EINTR)
      continue;
    if (r <= 0)
      return -1;
    p += r;
    n -= r;
  }
  return n ? -1 : 0;
}
static int pika_node(const char *node) {
  const char *name = strrchr(node, '/');
  if (!name || strncmp(node, "/dev/video", 10))
    return 0;
  name++;
  for (const char *p = name + 5; *p; p++)
    if (*p < '0' || *p > '9')
      return 0;
  char path[PATH_MAX], resolved[PATH_MAX], file[PATH_MAX], s[32];
  snprintf(path, sizeof(path), "/sys/class/video4linux/%s/device", name);
  if (!realpath(path, resolved))
    return 0;
  for (;;) {
    if (snprintf(file, sizeof(file), "%s/idVendor", resolved) >=
        (int)sizeof(file))
      return 0;
    FILE *f = fopen(file, "r");
    if (f) {
      int ok = fgets(s, sizeof(s), f) && strtoul(s, NULL, 16) == 0x2bc5;
      fclose(f);
      if (!ok)
        return 0;
      if (snprintf(file, sizeof(file), "%s/idProduct", resolved) >=
          (int)sizeof(file))
        return 0;
      f = fopen(file, "r");
      if (!f)
        return 0;
      unsigned long pid = fgets(s, sizeof(s), f) ? strtoul(s, NULL, 16) : 0;
      ok = (pid == 0x0c0b || pid == 0x069c);
      fclose(f);
      return ok;
    }
    char *slash = strrchr(resolved, '/');
    if (!slash || slash == resolved)
      return 0;
    *slash = 0;
  }
}
/* With PIKA_BROKER set, descriptors come from the host-side broker
 * (scripts/pika_broker.py), which finds the scanner again by serial after it
 * re-enumerates (calibration mode reboots it). The broker verifies identity. */
static int broker_open(const char *key) {
  const char *path = getenv("PIKA_BROKER");
  struct sockaddr_un a = {.sun_family = AF_UNIX};
  if (!path || strlen(path) >= sizeof(a.sun_path)) { errno = ENOENT; return -1; }
  strcpy(a.sun_path, path);
  int s = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
  if (s < 0) return -1;
  struct timeval t = {.tv_sec = 4};
  setsockopt(s, SOL_SOCKET, SO_RCVTIMEO, &t, sizeof(t));
  char req[8], reply[64] = {0};
  int n = snprintf(req, sizeof(req), "%s\n", key);
  union { struct cmsghdr h; char buf[CMSG_SPACE(sizeof(int))]; } control;
  struct iovec iov = {.iov_base = reply, .iov_len = sizeof(reply) - 1};
  struct msghdr msg = {.msg_iov = &iov, .msg_iovlen = 1, .msg_control = control.buf, .msg_controllen = sizeof(control.buf)};
  int fd = -1;
  if (!connect(s, (void *)&a, sizeof(a)) && send(s, req, n, MSG_NOSIGNAL) == n && recvmsg(s, &msg, MSG_CMSG_CLOEXEC) > 0) {
    struct cmsghdr *c = CMSG_FIRSTHDR(&msg);
    if (c && c->cmsg_level == SOL_SOCKET && c->cmsg_type == SCM_RIGHTS) memcpy(&fd, CMSG_DATA(c), sizeof(int));
    if (strncmp(reply, "OK", 2)) { if (fd >= 0) close(fd); fd = -1; errno = strncmp(reply, "ERR ", 4) ? EIO : atoi(reply + 4); }
  }
  int saved = errno; close(s); errno = saved;
  if (fd >= 0) fprintf(stderr, "OPEN %s via device broker\n", key);
  return fd;
}
static int node_open(const char *node, const char *key) {
  if (getenv("PIKA_BROKER")) return broker_open(key);
  if (!node || !pika_node(node)) { fprintf(stderr, "Refused non-scanner or unverified node\n"); errno = EACCES; return -1; }
  return open(node, O_RDWR | O_NONBLOCK | O_CLOEXEC | O_NOFOLLOW);
}
static int metadata_open(struct metadata_capture *m,const char *node,const char *key) {
  m->fd=node_open(node,key);if(m->fd<0)return -1;
  struct v4l2_format fmt={.type=V4L2_BUF_TYPE_META_CAPTURE};
  if(xioctl(m->fd,VIDIOC_G_FMT,&fmt)||fmt.fmt.meta.dataformat!=V4L2_META_FMT_UVC)return -1;
  struct v4l2_requestbuffers req={.count=16,.type=V4L2_BUF_TYPE_META_CAPTURE,.memory=V4L2_MEMORY_MMAP};
  if(xioctl(m->fd,VIDIOC_REQBUFS,&req)||!req.count||req.count>16)return -1;
  m->count=req.count;
  for(unsigned i=0;i<req.count;i++){
    struct v4l2_buffer b={.type=req.type,.memory=req.memory,.index=i};
    if(xioctl(m->fd,VIDIOC_QUERYBUF,&b))return -1;
    m->lengths[i]=b.length;m->maps[i]=mmap(NULL,b.length,PROT_READ|PROT_WRITE,MAP_SHARED,m->fd,b.m.offset);
    if(m->maps[i]==MAP_FAILED||xioctl(m->fd,VIDIOC_QBUF,&b))return -1;
  }
  enum v4l2_buf_type type=V4L2_BUF_TYPE_META_CAPTURE;
  if(xioctl(m->fd,VIDIOC_STREAMON,&type))return -1;
  m->streaming=1;fprintf(stderr,"METADATA STREAMON %s\n",node);return 0;
}
static void metadata_close(struct metadata_capture *m){
  if(m->fd<0)return;
  enum v4l2_buf_type type=V4L2_BUF_TYPE_META_CAPTURE;
  if(m->streaming&&xioctl(m->fd,VIDIOC_STREAMOFF,&type))cleanup_failed=1;
  for(unsigned i=0;i<m->count;i++)if(m->maps[i]&&m->maps[i]!=MAP_FAILED)munmap(m->maps[i],m->lengths[i]);
  struct v4l2_requestbuffers req={.type=type,.memory=V4L2_MEMORY_MMAP};
  if(xioctl(m->fd,VIDIOC_REQBUFS,&req))cleanup_failed=1;
  close(m->fd);m->fd=-1;
}
static unsigned metadata_parse_uvc(const unsigned char *data,unsigned bytesused,unsigned char *uvc,unsigned ep){
  unsigned length=0;
  for(unsigned pos=0;pos+12<=bytesused;){
    unsigned n=data[pos+10];if(n<2||pos+10+n>bytesused)break;
    if(n>=12&&(data[pos+11]&0x0c)==0x0c){
      memcpy(uvc,data+pos+10,n);length=n;
      if(ep<3&&shared_meta){memcpy(shared_meta->scr[ep],uvc+6,6);shared_meta->have_scr[ep]=1;}
      if(n>12)break;
    }
    pos+=10+n;
  }
  return length;
}
static void metadata_drain(struct metadata_capture *m,unsigned ep){
  if(m->fd<0)return;
  unsigned char uvc[256];
  for(unsigned attempt=0;attempt<16&&!stopping;attempt++){
    struct pollfd p={.fd=m->fd,.events=POLLIN};
    if(poll(&p,1,0)<=0)break;
    struct v4l2_buffer b={.type=V4L2_BUF_TYPE_META_CAPTURE,.memory=V4L2_MEMORY_MMAP};
    if(xioctl(m->fd,VIDIOC_DQBUF,&b))break;
    if(b.index<m->count&&b.bytesused<=m->lengths[b.index])metadata_parse_uvc(m->maps[b.index],b.bytesused,uvc,ep);
    if(xioctl(m->fd,VIDIOC_QBUF,&b))break;
  }
}
static unsigned metadata_frame(struct metadata_capture *m,uint32_t sequence,unsigned char *uvc,unsigned ep,unsigned node_count){
  if(m->have_pending){
    if(m->pending_sequence==sequence){unsigned n=m->pending_length;if(n)memcpy(uvc,m->pending,n);m->have_pending=0;m->pending_length=0;return n;}
    if(m->pending_sequence>sequence)return 0;
    m->have_pending=0;m->pending_length=0;
  }
  int timeout_ms=node_count==3?2:200;
  for(unsigned attempt=0;attempt<16&&!stopping;attempt++){
    struct pollfd p={.fd=m->fd,.events=POLLIN};
    if(poll(&p,1,timeout_ms)<=0)return 0;
    struct v4l2_buffer b={.type=V4L2_BUF_TYPE_META_CAPTURE,.memory=V4L2_MEMORY_MMAP};
    if(xioctl(m->fd,VIDIOC_DQBUF,&b))return 0;
    unsigned length=0;
    if(b.index<m->count&&b.bytesused<=m->lengths[b.index]){
      length=metadata_parse_uvc(m->maps[b.index],b.bytesused,uvc,ep);
      if(b.sequence>=sequence&&sequence<5)
        fprintf(stderr,"UVC metadata ep=%u sequence=%u bytes=%u header=%u flags=%02x scr0=%02x\n",
                ep,sequence,b.bytesused,length,length?uvc[1]:0,length>=7?uvc[6]:0);
    }
    uint32_t meta_sequence=b.sequence;
    if(xioctl(m->fd,VIDIOC_QBUF,&b))return 0;
    if(meta_sequence==sequence)return length;
    if(meta_sequence>sequence){m->have_pending=1;m->pending_sequence=meta_sequence;m->pending_length=length;if(length)memcpy(m->pending,uvc,length);return 0;}
  }
  return 0;
}
static void capture_close(struct capture *c) {
  if (c->fd < 0)
    return;
  if (c->streaming) {
    enum v4l2_buf_type type = V4L2_BUF_TYPE_VIDEO_CAPTURE;
    if (xioctl(c->fd, VIDIOC_STREAMOFF, &type)) cleanup_failed = 1;
  }
  metadata_close(&c->meta);
  for (unsigned i = 0; i < c->count; i++)
    if (c->maps[i] && c->maps[i] != MAP_FAILED)
      munmap(c->maps[i], c->lengths[i]);
  struct v4l2_requestbuffers req = {0};
  req.type = V4L2_BUF_TYPE_VIDEO_CAPTURE;
  req.memory = V4L2_MEMORY_MMAP;
  if (xioctl(c->fd, VIDIOC_REQBUFS, &req)) cleanup_failed = 1;
  if (c->have_format && xioctl(c->fd, VIDIOC_S_FMT, &c->previous_format)) cleanup_failed = 1;
  if (c->have_rate && xioctl(c->fd, VIDIOC_S_PARM, &c->previous_rate)) cleanup_failed = 1;
  fprintf(stderr, "CLOSED ep=%u: stream stopped, buffers released, prior format/rate restored (any ioctl error fails cleanup)\n", c->ep);
  close(c->fd);
  c->fd = -1;
}
static int capture_open(struct capture *c, const char *node, const char *metanode, unsigned ep, uint32_t fourcc, unsigned fps, unsigned width, unsigned height) {
  memset(c, 0, sizeof(*c));
  c->fd = -1;c->meta.fd=-1;
  static const char *const video_keys[3] = {"0:0", "2:0", "4:0"};
  static const char *const meta_keys[3] = {"0:1", "2:1", "4:1"};
  c->fd = node_open(node, ep < 3 ? video_keys[ep] : "0:0");
  if (c->fd < 0) { perror("open video device"); return -1; }
  if (!getenv("PIKA_BROKER")) fprintf(stderr, "OPEN %s verified Creality scanner\n", node);
  struct v4l2_capability cap = {0};
  if (xioctl(c->fd, VIDIOC_QUERYCAP, &cap) < 0)
    return -1;
  uint32_t caps = cap.capabilities & V4L2_CAP_DEVICE_CAPS ? cap.device_caps
                                                          : cap.capabilities;
  if (!(caps & V4L2_CAP_VIDEO_CAPTURE) || !(caps & V4L2_CAP_STREAMING))
    return -1;
  c->previous_format.type = V4L2_BUF_TYPE_VIDEO_CAPTURE;
  c->previous_rate.type = V4L2_BUF_TYPE_VIDEO_CAPTURE;
  c->have_format = !xioctl(c->fd, VIDIOC_G_FMT, &c->previous_format);
  c->have_rate = !xioctl(c->fd, VIDIOC_G_PARM, &c->previous_rate);
  if (!c->have_format || !c->have_rate) return -1;
  struct v4l2_format fmt = {0};
  fmt.type = V4L2_BUF_TYPE_VIDEO_CAPTURE;
  fmt.fmt.pix.width = width;
  fmt.fmt.pix.height = height;
  fmt.fmt.pix.pixelformat = fourcc;
  fmt.fmt.pix.field = V4L2_FIELD_NONE;
  if (xioctl(c->fd, VIDIOC_S_FMT, &fmt) < 0) return -1;
  fprintf(stderr, "NEGOTIATED: %ux%u fourcc=%.4s stride=%u size=%u\n",
          fmt.fmt.pix.width, fmt.fmt.pix.height, (char *)&fmt.fmt.pix.pixelformat,
          fmt.fmt.pix.bytesperline, fmt.fmt.pix.sizeimage);
  c->compressed = fourcc == V4L2_PIX_FMT_MJPEG;
  c->frame_bytes = c->compressed ? width * height * 3 : fmt.fmt.pix.sizeimage;
  if (fmt.fmt.pix.width != width || fmt.fmt.pix.height != height ||
      fmt.fmt.pix.pixelformat != fourcc || fmt.fmt.pix.sizeimage > MAX_BYTES ||
      (!c->compressed && (!fmt.fmt.pix.sizeimage || fmt.fmt.pix.bytesperline < width))) {
    fprintf(stderr, "Unsupported negotiated format\n"); return -1;
  }
  struct v4l2_streamparm sp = {0};
  sp.type = V4L2_BUF_TYPE_VIDEO_CAPTURE;
  sp.parm.capture.timeperframe.numerator = 1;
  sp.parm.capture.timeperframe.denominator = fps;
  if (xioctl(c->fd, VIDIOC_S_PARM, &sp) < 0 ||
      sp.parm.capture.timeperframe.numerator != 1 ||
      sp.parm.capture.timeperframe.denominator != fps)
    return -1;
  struct v4l2_requestbuffers req = {0};
  req.count = 16;
  req.type = V4L2_BUF_TYPE_VIDEO_CAPTURE;
  req.memory = V4L2_MEMORY_MMAP;
  if (xioctl(c->fd, VIDIOC_REQBUFS, &req) < 0 || !req.count || req.count > 16)
    return -1;
  c->count = req.count;
  for (unsigned i = 0; i < c->count; i++) {
    struct v4l2_buffer b = {0};
    b.type = req.type;
    b.memory = req.memory;
    b.index = i;
    if (xioctl(c->fd, VIDIOC_QUERYBUF, &b) < 0)
      return -1;
    c->lengths[i] = b.length;
    c->maps[i] = mmap(NULL, b.length, PROT_READ | PROT_WRITE, MAP_SHARED, c->fd,
                      b.m.offset);
    if (c->maps[i] == MAP_FAILED || xioctl(c->fd, VIDIOC_QBUF, &b) < 0)
      return -1;
  }
  if(metadata_open(&c->meta,metanode,ep<3?meta_keys[ep]:"0:1"))return -1;
  enum v4l2_buf_type type = V4L2_BUF_TYPE_VIDEO_CAPTURE;
  if (xioctl(c->fd, VIDIOC_STREAMON, &type) < 0)
    return -1;
  fprintf(stderr, "STREAMON: %s %ux%u %.4s %ufps raw physical buffers\n", node, width, height, (char *)&fourcc, fps);
  c->streaming = 1;
  return 0;
}
static int capture_frame(struct capture *c, unsigned char *out, uint32_t *header, unsigned char *meta, unsigned node_count) {
  struct pollfd p = {.fd = c->fd, .events = POLLIN};
  int r;
  do {
    r = poll(&p, 1, 2000);
  } while (r < 0 && errno == EINTR && !stopping);
  if (r <= 0 || !(p.revents & POLLIN)) {
    fprintf(stderr, "CAPTURE FAILED: poll=%d revents=0x%x after maximum 2000ms; errno=%d\n", r, p.revents, r < 0 ? errno : 0);
    return -1;
  }
  struct v4l2_buffer b = {0};
  b.type = V4L2_BUF_TYPE_VIDEO_CAPTURE;
  b.memory = V4L2_MEMORY_MMAP;
  if (xioctl(c->fd, VIDIOC_DQBUF, &b) < 0)
    return -1;
  if (b.sequence < 5 || !(b.sequence % 120)) fprintf(stderr, "DQBUF ep=%u: sequence=%u bytes=%u flags=0x%x timestamp=%ld.%06ld\n",
          c->ep, b.sequence, b.bytesused, b.flags, (long)b.timestamp.tv_sec, (long)b.timestamp.tv_usec);
  int ok = b.index < c->count && (c->compressed ? b.bytesused > 0 && b.bytesused <= MAX_BYTES : b.bytesused == c->frame_bytes) &&
           b.bytesused <= c->lengths[b.index] &&
           !(b.flags & V4L2_BUF_FLAG_ERROR);
  if (ok) {
    memcpy(out, c->maps[b.index], b.bytesused);
    uint64_t us = (uint64_t)b.timestamp.tv_sec * 1000000 + b.timestamp.tv_usec;
    header[1] = b.bytesused; header[2] = b.sequence; header[3] = b.flags;
    header[4] = us; header[5] = us >> 32;
  }
  uint32_t seq = b.sequence, bytes = b.bytesused, flags = b.flags;
  if (xioctl(c->fd, VIDIOC_QBUF, &b) < 0)
    return -1;
  if (!ok) {
    metadata_drain(&c->meta, c->ep);
    if (c->skipped_logged++ < 5)
      fprintf(stderr, "CAPTURE SKIP ep=%u: bad/short frame seq=%u bytes=%u flags=0x%x\n", c->ep, seq, bytes, flags);
    return 1;
  }
  header[6]=metadata_frame(&c->meta,header[2],meta,c->ep,node_count);
  if(node_count==3&&header[6]<=12){
    uint64_t now_us=((uint64_t)header[5]<<32)|header[4];
    uint32_t pts=(uint32_t)now_us;
    unsigned char hdr_flags=header[6]==12?(meta[1]|0x8c):0x8c;
    if(header[6]<12){
      if(shared_meta&&shared_meta->have_scr[c->ep]){
        memcpy(meta+6,shared_meta->scr[c->ep],6);
      }else{
        memset(meta+6,0,6);
        if(c->ep==0)meta[6]=0xa2;
      }
    }
    meta[0]=12; meta[1]=hdr_flags;
    memcpy(meta+2,&pts,4);
    header[6]=12;
  }
  return 0;
}

/* Authenticated private protocol v1. Setup: token[64], magic/endpoint/fourcc/fps
 * uint32 little endian. Reply errno uint32. 'N': header[8] then raw payload.
 * Header = errno, length, native sequence, flags, monotonic usec lo/hi, 0, 0.
 * 'S': stop, restore original format/rate, reply errno and close connection.
 * Both camera endpoints can stream concurrently in separate child processes.
 */
static void client(int sock, const char **nodes, unsigned node_count) {
  char token[64], expected[64] = {0}; uint32_t req[6], status = 0;
  const char *secret = getenv("PIKA_CAMERA_TOKEN");
  if (!secret || strlen(secret) >= sizeof(expected)) return;
  strcpy(expected, secret);
  if (all(sock, token, 64, 0) || memcmp(token, expected, 64) || all(sock, req, sizeof(req), 0)) return;
  unsigned ep = req[1], width = req[4], height = req[5];
  int is_color = (node_count == 3) ? (ep == 2) : (ep == 1);
  if (req[0] != 0x314b4950 || ep >= node_count || !width || !height || width > 1920 || height > 1080 ||
      (req[2] != V4L2_PIX_FMT_MJPEG && req[2] != (is_color ? V4L2_PIX_FMT_YUYV : V4L2_PIX_FMT_GREY) &&
       !(!is_color && req[2] == v4l2_fourcc('Y','1','0',' ')) &&
       !(is_color && (req[2] == V4L2_PIX_FMT_NV12 || req[2] == V4L2_PIX_FMT_BGR24))) ||
      !req[3] || req[3] > (is_color ? 60u : 120u)) return;
  char lockname[32]; snprintf(lockname, sizeof(lockname), "frame-endpoint-%u.lock", ep);
  int lockfd = open(lockname, O_CREAT | O_RDWR | O_CLOEXEC | O_NOFOLLOW, 0600);
  if (lockfd < 0 || flock(lockfd, LOCK_EX | LOCK_NB)) {
    status = EBUSY; all(sock, &status, 4, 1); if (lockfd >= 0) close(lockfd); return;
  }
  int convert_nv12 = is_color && req[2] == V4L2_PIX_FMT_NV12;
  int convert_rgb = is_color && req[2] == V4L2_PIX_FMT_BGR24;
  int convert_color = convert_nv12 || convert_rgb;
  const char *meta_env = ep == 0 ? "PIKA_METADATA_0" : ep == 1 ? "PIKA_METADATA_1" : "PIKA_METADATA_2";
  struct capture c = {.fd = -1};
  if (capture_open(&c, nodes[ep], getenv(meta_env), ep, convert_color ? V4L2_PIX_FMT_MJPEG : req[2], req[3], width, height)) status = errno ? errno : EIO;
  c.ep = ep;
  if (!all(sock, &status, 4, 1) && !status) {
    unsigned char *pixels = malloc(MAX_BYTES);
    unsigned char *converted = convert_color ? malloc(width * height * 3) : NULL;
    unsigned char *argb = convert_rgb ? malloc(width * height * 4) : NULL;
    if(convert_rgb)fprintf(stderr,"COLOR CONVERSION: real MJPEG decoded to BGR24; original UVC metadata preserved\n");
    if(convert_nv12)fprintf(stderr,"COLOR CONVERSION: real MJPEG decoded to NV12; original UVC metadata preserved\n");
    char op;
    while (pixels && (!convert_color||converted)&&(!convert_rgb||argb) && !stopping && !all(sock, &op, 1, 0)) {
      if (op == 'S') {
        capture_close(&c); status = cleanup_failed ? EIO : 0;
        all(sock, &status, 4, 1); break;
      }
      if (op != 'N') break;
      uint32_t h[8] = {0};unsigned char meta[256]={0};
      unsigned char *output=pixels;
      unsigned max_skips=node_count==3?64:8;
      for(unsigned skipped=0;skipped<max_skips;skipped++){
        memset(h,0,sizeof(h));
        int cr=capture_frame(&c,pixels,h,meta,node_count);
        if(cr<0){h[0]=errno?errno:EIO;break;}
        if(cr>0)continue;
        if(node_count==2&&!h[6]){h[1]=0;continue;}
        if(convert_color){
          int mw=0,mh=0;
          if(MJPGSize(pixels,h[1],&mw,&mh)||(unsigned)mw!=width||(unsigned)mh!=height||
             (convert_rgb?(MJPGToARGB(pixels,h[1],argb,width*4,width,height,width,height)||ARGBToRGB24(argb,width*4,converted,width*3,width,height)):MJPGToNV12(pixels,h[1],converted,width,converted+width*height,width,width,height,width,height))){
            if(node_count==2){h[0]=EILSEQ;fprintf(stderr,"MJPEG color conversion failed\n");break;}
            fprintf(stderr,"MJPEG skip ep=%u corrupt frame seq=%u bytes=%u\n",c.ep,h[2],h[1]);
            h[1]=0;continue;
          }
          h[1]=convert_rgb?width*height*3:width*height*3/2;output=converted;
        }
        break;
      }
      if(!h[0]&&!h[1]){
        h[0]=node_count==2?ENODATA:ETIMEDOUT;
        fprintf(stderr,node_count==2?"No paired UVC metadata after 8 frames\n":"No valid frame after 64 skips\n");
      }
      if (all(sock, h, sizeof(h), 1) || h[0] || all(sock, output, h[1], 1) || all(sock,meta,h[6],1)) break;
    }
    free(argb);free(converted);free(pixels);
  }
  capture_close(&c); close(lockfd);
}
int main(int argc, char **argv) {
  if ((argc != 3 && argc != 4) || !pika_node(argv[1]) || !pika_node(argv[2]) || (argc == 4 && !pika_node(argv[3]))) return 2;
  unsigned node_count = (unsigned)(argc - 1);
  const char *port = getenv("PIKA_CAMERA_PORT"); char *end;
  long number = port ? strtol(port, &end, 10) : 0;
  if (!number || *end || number < 1024 || number > 65535) return 2;
  shared_meta = mmap(NULL, sizeof(*shared_meta), PROT_READ | PROT_WRITE, MAP_SHARED | MAP_ANONYMOUS, -1, 0);
  if (shared_meta == MAP_FAILED) return 2;
  struct sigaction sa = {.sa_handler = stop_handler};
  sigaction(SIGTERM, &sa, NULL); sigaction(SIGINT, &sa, NULL); signal(SIGPIPE, SIG_IGN);
  int listener = socket(AF_INET, SOCK_STREAM | SOCK_CLOEXEC, 0), yes = 1;
  if (listener < 0) return 2;
  setsockopt(listener, SOL_SOCKET, SO_REUSEADDR, &yes, sizeof(yes));
  struct sockaddr_in a = {.sin_family = AF_INET, .sin_port = htons(number), .sin_addr.s_addr = htonl(INADDR_LOOPBACK)};
  if (bind(listener, (void *)&a, sizeof(a)) || listen(listener, 2)) return 2;
  pid_t children[8] = {0};
  puts("READY private Pika raw frame service v1"); fflush(stdout);
  while (!stopping) {
    for (unsigned i = 0; i < 8; i++) if (children[i]) {
      int status; if (waitpid(children[i], &status, WNOHANG) > 0) { if (status) cleanup_failed = 1; children[i] = 0; }
    }
    struct pollfd p = {.fd = listener, .events = POLLIN};
    if (poll(&p, 1, 100) <= 0) continue;
    int sock = accept4(listener, NULL, NULL, SOCK_CLOEXEC); if (sock < 0) continue;
    setsockopt(sock,IPPROTO_TCP,TCP_NODELAY,&yes,sizeof(yes));
    struct timeval timeout = {.tv_sec = 4};
    setsockopt(sock, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof(timeout));
    setsockopt(sock, SOL_SOCKET, SO_SNDTIMEO, &timeout, sizeof(timeout));
    unsigned i; for (i = 0; i < 8 && children[i]; i++);
    if (i == 8) { close(sock); continue; }
    pid_t pid = fork();
    if (!pid) { close(listener); cleanup_failed = 0; client(sock, (const char **)&argv[1], node_count); close(sock); _exit(cleanup_failed ? 3 : 0); }
    if (pid > 0) children[i] = pid;
    close(sock);
  }
  close(listener);
  for (unsigned i = 0; i < 8; i++) if (children[i]) kill(children[i], SIGTERM);
  for (unsigned i = 0; i < 8; i++) if (children[i]) { int status; waitpid(children[i], &status, 0); if (status) cleanup_failed = 1; }
  return cleanup_failed ? 3 : 0;
}
