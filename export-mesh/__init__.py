import struct
import sys
import ctypes
import traceback
import renderdoc as rd
import qrenderdoc as qrd
from PySide2.QtWidgets import QFileDialog

def alloc_console():
    """在 Windows 平台上为 RenderDoc 分配并启动一个控制台窗口以查看 print 输出"""
    if sys.platform.startswith('win'):
        try:
            kernel32 = ctypes.windll.kernel32
            # GetConsoleWindow 为 0 说明当前没有附加控制台
            if kernel32.GetConsoleWindow() == 0:
                kernel32.AllocConsole()
                sys.stdout = open('CONOUT$', 'w', encoding='utf-8')
                sys.stderr = open('CONOUT$', 'w', encoding='utf-8')
                print("========================================")
                print(" RenderDoc Python Console Initialized")
                print("========================================")
        except Exception as e:
            pass

def unpack_vertex_data(fmt: rd.ResourceFormat, data: bytes, offset: int):
    """
    根据官方 decode_mesh.py 示例重写的健壮解包函数
    自动适配 Float16/Float32/UNorm 等不同游戏常见的格式
    """
    count = fmt.compCount
    width = fmt.compByteWidth
    ctype = fmt.compType
    
    try:
        if width == 4:
            if ctype == rd.CompType.Float:
                return struct.unpack_from(f"<{count}f", data, offset)
            elif ctype == rd.CompType.UInt:
                return struct.unpack_from(f"<{count}I", data, offset)
            elif ctype == rd.CompType.SInt:
                return struct.unpack_from(f"<{count}i", data, offset)
        elif width == 2:
            if ctype == rd.CompType.Float:
                # Python 3.6+ 支持 'e' 解析 Float16 (Half)
                return struct.unpack_from(f"<{count}e", data, offset)
            elif ctype == rd.CompType.UInt:
                return struct.unpack_from(f"<{count}H", data, offset)
            elif ctype == rd.CompType.SInt:
                return struct.unpack_from(f"<{count}h", data, offset)
            elif ctype == rd.CompType.UNorm:
                raw = struct.unpack_from(f"<{count}H", data, offset)
                return tuple(float(x) / 65535.0 for x in raw)
            elif ctype == rd.CompType.SNorm:
                raw = struct.unpack_from(f"<{count}h", data, offset)
                return tuple(max(-1.0, float(x) / 32767.0) for x in raw)
        elif width == 1:
            if ctype == rd.CompType.UInt:
                return struct.unpack_from(f"<{count}B", data, offset)
            elif ctype == rd.CompType.SInt:
                return struct.unpack_from(f"<{count}b", data, offset)
            elif ctype == rd.CompType.UNorm:
                raw = struct.unpack_from(f"<{count}B", data, offset)
                return tuple(float(x) / 255.0 for x in raw)
            elif ctype == rd.CompType.SNorm:
                raw = struct.unpack_from(f"<{count}b", data, offset)
                return tuple(max(-1.0, float(x) / 127.0) for x in raw)
    except struct.error:
        pass # 超出边界时返回全 0 安全降级
    
    return (0.0,) * count


class RobustMeshExporter(qrd.CaptureViewer):
    def __init__(self, ctx: qrd.CaptureContext, version: str):
        super().__init__()
        self.ctx = ctx
        
        # 加载时立即弹出控制台
        alloc_console()
        print("Loaded RobustMeshExporter extension.")
        
        ctx.AddCaptureViewer(self)
        ctx.Extensions().RegisterWindowMenu(qrd.WindowMenu.Tools, ["Export Input Mesh (Stable)"], self.export_mesh_cb)

    def export_mesh_cb(self, ctx: qrd.CaptureContext, data: str):
        if not self.ctx.IsCaptureLoaded(): 
            print("WARNING: No capture loaded!")
            return
            
        action = self.ctx.CurSelectedAction()
        if not action: 
            print("WARNING: No action (drawcall) selected!")
            return
        
        filename, _ = QFileDialog.getSaveFileName(None, "Save Mesh", "", "OBJ Files (*.obj)")
        if not filename: return
        
        print(f"\n[Invoked] Preparing to export mesh to: {filename}")
        self.ctx.Replay().AsyncInvoke("ExportMesh", lambda controller: self.do_export(controller, filename, action))

    def do_export(self, controller: rd.ReplayController, filename: str, draw: rd.ActionDescription):
        try:
            state = controller.GetPipelineState()
            ib = state.GetIBuffer()
            vbs = state.GetVBuffers()
            attrs = state.GetVertexInputs()

            print(f"DEBUG: Processing Drawcall Event {draw.eventId}, Indices count: {draw.numIndices}")

            # 1. 提取索引信息
            indices =[]
            if (draw.flags & rd.ActionFlags.Indexed):
                print("DEBUG: Fetching Indexed Draw Data...")
                # 优化：只读取需要的索引范围段落，减少 IPC 通信开销
                ib_len = draw.numIndices * ib.byteStride
                ib_offset = ib.byteOffset + draw.indexOffset * ib.byteStride
                ib_raw = controller.GetBufferData(ib.resourceId, ib_offset, ib_len)
                
                fmt = '<H' if ib.byteStride == 2 else '<I'
                if ib.byteStride == 1: fmt = '<B' # 兼容极其罕见的 8-bit Index
                
                for i in range(draw.numIndices):
                    try:
                        val = struct.unpack_from(fmt, ib_raw, i * ib.byteStride)[0]
                        indices.append(val + draw.baseVertex)
                    except struct.error:
                        break
            else:
                print("DEBUG: Fetching Non-Indexed Draw Data...")
                indices = list(range(draw.vertexOffset, draw.vertexOffset + draw.numIndices))

            if not indices:
                print("ERROR: Failed to fetch any indices!")
                return

            # 2. 匹配 Vertex Attribute
            pos_attr = next((a for a in attrs if "POS" in a.name.upper()), None)
            uv_attr = next((a for a in attrs if "TEX" in a.name.upper() or "UV" in a.name.upper()), None)

            if not pos_attr:
                print("ERROR: Could not find any POSITION attribute. Are you selecting a valid geometry drawcall?")
                return

            # 3. 缓存并提取 VB（解决旧版本 for 循环导致卡死的问题的核心）
            vb_cache = {}
            def fetch_vb(vb_idx):
                if vb_idx >= len(vbs): return b"", None
                if vb_idx not in vb_cache:
                    vb = vbs[vb_idx]
                    print(f"DEBUG: Fetching Vertex Buffer Resource {vb.resourceId} at slot {vb_idx}")
                    # 一次性取回该资源所有的内存数据
                    vb_cache[vb_idx] = controller.GetBufferData(vb.resourceId, vb.byteOffset, 0)
                return vb_cache[vb_idx], vbs[vb_idx]

            pos_vb_raw, pos_vb = fetch_vb(pos_attr.vertexBuffer)
            uv_vb_raw = uv_vb = None
            if uv_attr:
                uv_vb_raw, uv_vb = fetch_vb(uv_attr.vertexBuffer)

            if not pos_vb:
                print("ERROR: Position Vertex Buffer is invalid or missing.")
                return

            # 4. OBJ 处理逻辑（剔除重复顶点，生成独立 Index）
            unique_verts = {}
            obj_v_count = 1
            
            v_lines =[]
            vt_lines = []
            f_lines =[]

            topo = state.GetPrimitiveTopology()
            print(f"DEBUG: Draw Topology is {topo.name}")
            
            # 兼容处理 TriangleStrip
            step = 1 if topo == rd.Topology.TriangleStrip else 3

            for i in range(0, len(indices) - 2, step):
                if topo == rd.Topology.TriangleStrip:
                    # 修复 Winding order 缠绕顺序，否则背面会被剔除
                    if i % 2 == 0:
                        face_indices = [indices[i], indices[i+1], indices[i+2]]
                    else:
                        face_indices = [indices[i], indices[i+2], indices[i+1]]
                    
                    # 自动剔除退化三角形（顶点重复的面）
                    if len(set(face_indices)) < 3:
                        continue
                else:
                    face_indices = [indices[i], indices[i+1], indices[i+2]]

                face_obj_indices =[]
                for idx in face_indices:
                    if idx not in unique_verts:
                        unique_verts[idx] = obj_v_count
                        obj_v_count += 1
                        
                        # 按照 format 读取位置坐标
                        v_offset = pos_attr.byteOffset + (idx * pos_vb.byteStride)
                        pos_val = unpack_vertex_data(pos_attr.format, pos_vb_raw, v_offset)
                        px = pos_val[0] if len(pos_val) > 0 else 0.0
                        py = pos_val[1] if len(pos_val) > 1 else 0.0
                        pz = pos_val[2] if len(pos_val) > 2 else 0.0
                        v_lines.append(f"v {px:.6f} {py:.6f} {pz:.6f}\n")
                        
                        # 按照 format 读取 UV
                        if uv_attr and uv_vb:
                            uv_offset = uv_attr.byteOffset + (idx * uv_vb.byteStride)
                            uv_val = unpack_vertex_data(uv_attr.format, uv_vb_raw, uv_offset)
                            u = uv_val[0] if len(uv_val) > 0 else 0.0
                            v = uv_val[1] if len(uv_val) > 1 else 0.0
                            vt_lines.append(f"vt {u:.6f} {v:.6f}\n")
                            
                    face_obj_indices.append(unique_verts[idx])
                    
                # OBJ 格式规定 Face 要单独成行
                if uv_attr and uv_vb:
                    f_lines.append(f"f {face_obj_indices[0]}/{face_obj_indices[0]} "
                                   f"{face_obj_indices[1]}/{face_obj_indices[1]} "
                                   f"{face_obj_indices[2]}/{face_obj_indices[2]}\n")
                else:
                    f_lines.append(f"f {face_obj_indices[0]} "
                                   f"{face_obj_indices[1]} "
                                   f"{face_obj_indices[2]}\n")

            # 5. 落盘写入文件
            try:
                print(f"DEBUG: Saving {len(v_lines)} unique vertices and {len(f_lines)} faces...")
                with open(filename, 'w') as f:
                    f.write(f"# Exported via RobustMeshExporter\n")
                    f.write(f"# Original Drawcall: {draw.eventId}\n")
                    f.writelines(v_lines)
                    f.writelines(vt_lines)
                    f.writelines(f_lines)
                
                print(f"SUCCESS: Export completed correctly -> {filename}\n")

            except Exception as e:
                print(f"CRITICAL ERROR during file write: {str(e)}")
                traceback.print_exc()
        except Exception as e:
            print(f"CRITICAL ERROR during file write: {str(e)}")
            traceback.print_exc()

def register(version: str, ctx: qrd.CaptureContext):
    return RobustMeshExporter(ctx, version)