import struct
import renderdoc as rd
import qrenderdoc as qrd
from PySide2.QtWidgets import QFileDialog

class RobustMeshExporter(qrd.CaptureViewer):
    def __init__(self, ctx: qrd.CaptureContext, version: str):
        super().__init__()
        self.ctx = ctx
        ctx.AddCaptureViewer(self)
        ctx.Extensions().RegisterWindowMenu(qrd.WindowMenu.Tools, ["Export Input Mesh (Stable)"], self.export_mesh_cb)

    def export_mesh_cb(self, ctx: qrd.CaptureContext, data: str):
        if not self.ctx.IsCaptureLoaded(): return
        action = self.ctx.CurSelectedAction()
        if not action: return
        
        filename, _ = QFileDialog.getSaveFileName(None, "Save Mesh", "", "OBJ Files (*.obj)")
        if not filename: return
        
        # 异步处理，防止 UI 卡死
        self.ctx.Replay().AsyncInvoke("ExportMesh", lambda controller: self.do_export(controller, filename, action))

    def do_export(self, controller: rd.ReplayController, filename: str, draw: rd.ActionDescription):
        state = controller.GetPipelineState()
        ib = state.GetIBuffer()
        vbs = state.GetVBuffers()
        attrs = state.GetVertexInputs()

        print(f"DEBUG: Processing Drawcall {draw.eventId}, Indices: {draw.numIndices}")

        # 1. 获取索引
        indices = []
        if (draw.flags & rd.ActionFlags.Indexed):
            # 获取完整 IB 数据
            ib_raw = controller.GetBufferData(ib.resourceId, ib.byteOffset, 0)
            # 计算起始位置
            start = draw.indexOffset * ib.byteStride
            fmt = '<H' if ib.byteStride == 2 else '<I'
            for i in range(draw.numIndices):
                val = struct.unpack_from(fmt, ib_raw, start + i * ib.byteStride)[0]
                indices.append(val + draw.baseVertex)
        else:
            indices = list(range(draw.vertexOffset, draw.vertexOffset + draw.numIndices))

        # 2. 找到 Position 和 UV 属性
        pos_attr = next((a for a in attrs if "POS" in a.name.upper()), None)
        uv_attr = next((a for a in attrs if "TEX" in a.name.upper() or "UV" in a.name.upper()), None)

        if not pos_attr:
            print("ERROR: Could not find POSITION attribute!")
            return

        # 3. 准备写入 OBJ
        try:
            with open(filename, 'w') as f:
                # 缓存已写入的顶点，避免 OBJ 重复写入
                written_verts = {}
                v_count = 1

                for idx in indices:
                    # 读取顶点数据 (从所属 VB 中提取)
                    vb = vbs[pos_attr.vertexBuffer]
                    vb_raw = controller.GetBufferData(vb.resourceId, vb.byteOffset, 0)
                    
                    # 关键计算：Offset = BaseOffset + VertexIndex * Stride + AttrOffset
                    v_offset = pos_attr.byteOffset + (idx * vb.byteStride)
                    
                    # 假设 Pos 是 float3 (12 bytes)
                    pos_data = struct.unpack_from("<fff", vb_raw, v_offset)
                    
                    # 写入顶点
                    f.write(f"v {pos_data[0]} {pos_data[1]} {pos_data[2]}\n")
                    
                    # 写入 UV (如果存在)
                    if uv_attr:
                        uv_vb = vbs[uv_attr.vertexBuffer]
                        uv_raw = controller.GetBufferData(uv_vb.resourceId, uv_vb.byteOffset, 0)
                        uv_offset = uv_attr.byteOffset + (idx * uv_vb.byteStride)
                        uv_data = struct.unpack_from("<ff", uv_raw, uv_offset)
                        f.write(f"vt {uv_data[0]} {uv_data[1]}\n")
                    
                    # 写入索引面 (简化处理，每个三个索引构成一个面)
                    # 注意：为了让 OBJ 文件正确显示，我们按每三个顶点输出一个面
                    if v_count % 3 == 0:
                        f.write(f"f {v_count-2}/{v_count-2} {v_count-1}/{v_count-1} {v_count}/{v_count}\n")
                    
                    v_count += 1
            
            print(f"SUCCESS: Exported to {filename}")

        except Exception as e:
            print(f"CRITICAL ERROR during file write: {str(e)}")
            import traceback
            traceback.print_exc()

def register(version: str, ctx: qrd.CaptureContext):
    return RobustMeshExporter(ctx, version)