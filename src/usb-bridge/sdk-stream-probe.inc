/* Called after genuine scan-library initialization and device enumeration.
 * Callback owns each SDK frame and releases it after checking/saving bytes. */
static P (*frame_data)(P,P*);
static U (*frame_size)(P,P*);
static unsigned long long (*frame_time)(P,P*);
static void (*delete_frame)(P,P*);
static long InterlockedIncrement(volatile long *p){return __atomic_add_fetch(p,1,__ATOMIC_SEQ_CST);}
__declspec(dllimport) U GetTickCount(void);
__declspec(dllimport) P CreateFileA(const char*,U,U,P,U,U,P);
__declspec(dllimport) I CloseHandle(P);
static volatile long frame_counts[3], frame_bad[3];
static unsigned long long last_times[3];
static const char *frame_names[]={"usb-sdk-color.bin","usb-sdk-left.bin","usb-sdk-right.bin"};
static void stream_callback(P frame,void *user){
 U slot=(U)(unsigned long long)user;P e=0;
 U size=frame_size(frame,&e);P data=e?0:frame_data(frame,&e);
 unsigned long long stamp=e?0:frame_time(frame,&e);
 if(e||!data||!size||!stamp||size>16*1024*1024)InterlockedIncrement(&frame_bad[slot]);
 else {
   long n=InterlockedIncrement(&frame_counts[slot]);
   if(n>1&&stamp<=last_times[slot])InterlockedIncrement(&frame_bad[slot]);
   last_times[slot]=stamp;
   if(n==1){P file=CreateFileA(frame_names[slot],0x40000000,0,0,2,0x80,0);U written;
     if(file!=(P)-1){WriteFile(file,data,size,&written,0);CloseHandle(file);}
   }
 }
 e=0;delete_frame(frame,&e);
}
static void stream_test(P lib,P sensorlist){
 P (*get)(P,I,P*)=api(lib,"ob_sensor_list_get_sensor_by_type");
 P (*profiles)(P,P*)=api(lib,"ob_sensor_get_stream_profile_list");
 P (*profile)(P,U,U,I,U,P*)=api(lib,"ob_stream_profile_list_get_video_stream_profile");
 void (*start)(P,P,void (*)(P,void*),void*,P*)=api(lib,"ob_sensor_start");
 void (*stop)(P,P*)=api(lib,"ob_sensor_stop");
 void (*delp)(P,P*)=api(lib,"ob_delete_stream_profile");
 void (*delpl)(P,P*)=api(lib,"ob_delete_stream_profile_list");
 void (*dels)(P,P*)=api(lib,"ob_delete_sensor");
 frame_data=api(lib,"ob_frame_data");frame_size=api(lib,"ob_frame_data_size");
 frame_time=api(lib,"ob_frame_time_stamp_us");delete_frame=api(lib,"ob_delete_frame");
 I color_format=5;char rgbtest[8],pidbuf[16]={0};
 I is_ferret=GetEnvironmentVariableA("PIKA_USB_PID",pidbuf,sizeof(pidbuf))==4&&pidbuf[0]=='0'&&pidbuf[1]=='6'&&pidbuf[2]=='9'&&pidbuf[3]=='c';
 if(GetEnvironmentVariableA("PIKA_STREAM_RGB",rgbtest,sizeof(rgbtest))||is_ferret)color_format=22;
 P sensors[3]={0},lists[3]={0},pr[3]={0},e=0;I types[3]={2,6,7};
 for(U i=0;i<3;i++){
  sensors[i]=get(sensorlist,types[i],&e);check("stream sensor",e);
  lists[i]=profiles(sensors[i],&e);check("stream profiles",e);
  U w=1280,h=is_ferret?(i?800:720):960,rate=is_ferret?20:(i?60:30);
  pr[i]=profile(lists[i],w,h,i?9:color_format,rate,&e);check("stream select Y8/MJPG",e);
 }
 for(U cycle=0;cycle<2;cycle++){
  for(U i=0;i<3;i++){frame_counts[i]=frame_bad[i]=0;last_times[i]=0;
   out("START sensor=");num(types[i]);out(" cycle=");num(cycle);out("\r\n");
   start(sensors[i],pr[i],stream_callback,(void*)(unsigned long long)i,&e);check("start stream",e);
  }
  Sleep(4000);
  for(I i=2;i>=0;i--){stop(sensors[i],&e);check("stop stream",e);}
  I passed=1;
  for(U i=0;i<3;i++){
   out("FRAMES sensor=");num(types[i]);out(" count=");num(frame_counts[i]);out(" invalid=");num(frame_bad[i]);out(" timestamp_us_hi32=");num((U)(last_times[i]>>32));out(" low32=");num((U)last_times[i]);out("\r\n");
   if(frame_counts[i]<3||frame_bad[i])passed=0;
  }
  if(!passed){out("FAILED: SDK streaming acceptance\r\n");ExitProcess(3);}
 }
 for(U i=0;i<3;i++){delp(pr[i],&e);check("delete profile",e);delpl(lists[i],&e);check("delete profiles",e);dels(sensors[i],&e);check("delete sensor",e);}
 out("PASSED: three real SDK camera streams, including stop/restart. App preview/scanning still requires validation.\r\n");
}
static void pipeline_test(P lib,P dev){
 void (*sw)(P,const char*,P*)=api(lib,"ob_device_switch_depth_work_mode_by_name");
 P (*mkpipe)(P,P*)=api(lib,"ob_create_pipeline_with_device");
 void (*delpipe)(P,P*)=api(lib,"ob_delete_pipeline");
 P (*mkcfg)(P*)=api(lib,"ob_create_config");
 void (*delcfg)(P,P*)=api(lib,"ob_delete_config");
 P (*plist)(P,I,P*)=api(lib,"ob_pipeline_get_stream_profile_list");
 P (*vprof)(P,U,U,I,U,P*)=api(lib,"ob_stream_profile_list_get_video_stream_profile");
 void (*enable)(P,P,P*)=api(lib,"ob_config_enable_stream");
 void (*sync)(P,P*)=api(lib,"ob_pipeline_enable_frame_sync");
 void (*pstart)(P,P,P*)=api(lib,"ob_pipeline_start_with_config");
 void (*pstop)(P,P*)=api(lib,"ob_pipeline_stop");
 P (*waitfs)(P,U,P*)=api(lib,"ob_pipeline_wait_for_frameset");
 U (*fscount)(P,P*)=api(lib,"ob_frameset_frame_count");
 void (*delp)(P,P*)=api(lib,"ob_delete_stream_profile");
 void (*delpl)(P,P*)=api(lib,"ob_delete_stream_profile_list");
 delete_frame=api(lib,"ob_delete_frame");
 P e=0;
 sw(dev,"In_scene Calibration",&e);if(e){out("WARN switchDepthWorkMode: ");out(message(e));out("\r\n");e=0;}
 P pipe=mkpipe(dev,&e);check("create pipeline",e);
 P cfg=mkcfg(&e);check("create config",e);
 I types[3]={2,6,7},fmts[3]={22,9,9};U hs[3]={720,800,800};
 for(U i=0;i<3;i++){
  P pl=plist(pipe,types[i],&e);check("pipeline profiles",e);
  P pr=vprof(pl,1280,hs[i],fmts[i],20,&e);check("pipeline profile",e);
  enable(cfg,pr,&e);check("enable stream",e);
  delp(pr,&e);check("del profile",e);delpl(pl,&e);check("del profiles",e);
 }
 sync(pipe,&e);check("enable frame sync",e);
 for(U cycle=0;cycle<2;cycle++){
  out("PIPELINE START cycle=");num(cycle);out("\r\n");
  pstart(pipe,cfg,&e);check("pipeline start",e);
  U sets=0,full_sets=0,t0=GetTickCount();
  while(GetTickCount()-t0<6000){
   P fs=waitfs(pipe,100,&e);if(e){e=0;continue;}
   if(fs){sets++;U fc=fscount(fs,&e);e=0;if(fc>=3)full_sets++;delete_frame(fs,&e);e=0;}
  }
  pstop(pipe,&e);check("pipeline stop",e);
  out("PIPELINE STOP cycle=");num(cycle);out(" sets=");num(sets);out(" full3=");num(full_sets);out("\r\n");
 }
 delcfg(cfg,&e);check("del config",e);delpipe(pipe,&e);check("del pipeline",e);
}
