import os
import struct
import renderdoc as rd
import qrenderdoc as qrd

# 兼容不同的 PySide 版本
try:
    from PySide2.QtWidgets import QFileDialog, QMessageBox
except ImportError:
    from PySide6.QtWidgets import QFileDialog, QMessageBox

class MeshExporterExtension(qrd.CaptureViewer):
    def __init__(self, ctx: qrd.CaptureContext, version: str):
        super().__init__()
        self.ctx = ctx
        self.version = version
        
        # 将插件注册到RenderDoc UI以监听事件
        ctx.AddCaptureViewer(self)
        
        # 【重点修复】RenderDoc 1.2+ 之后使用 Extensions() 来管理插件 UI
        # 这一行会将按钮注册到顶部工具栏菜单: Tools -> Export Current Mesh & Textures (OBJ)
        ctx.Extensions().RegisterWindowMenu(
            qrd.WindowMenu.Tools,["Export Current Mesh & Textures (OBJ)"], 
            self.export_mesh_cb
        )

    def OnCaptureLoaded(self): pass
    def OnCaptureClosed(self): pass
    def OnSelectedEventChanged(self, event): pass
    def OnEventChanged(self, event): pass

    def export_mesh_cb(self, ctx: qrd.CaptureContext, data: str):
        if not self.ctx.IsCaptureLoaded():
            QMessageBox.warning(None, "Error", "No capture is currently loaded!")
            return
            
        action = None
        if hasattr(self.ctx, "CurSelectedAction"):
            action = self.ctx.CurSelectedAction()
        elif hasattr(self.ctx, "CurAction"):
            action = self.ctx.CurAction()
            
        if not action:
            QMessageBox.warning(None, "Error", "No action/drawcall selected!")
            return

        if action.numIndices == 0:
            QMessageBox.warning(None, "Error", "Current action has no indices/vertices.")
            return

        filename, _ = QFileDialog.getSaveFileName(None, "Save Mesh as OBJ", "", "OBJ Files (*.obj)")
        if not filename:
            return
            
        self.ctx.Replay().AsyncInvoke("ExportMesh", lambda controller: self.do_export(controller, filename, action))

    def do_export(self, controller: rd.ReplayController, filename: str, action):
        """后台导出的核心逻辑"""
        state = controller.GetPipelineState()
        ib = state.GetIBuffer()
        vbs = state.GetVBuffers()
        attrs = state.GetVertexInputs()

        print(f"Exporting Action EID: {action.eventId} to {filename} ...")

        # ==========================================
        # 1. 提取 Indices (索引数据)
        # ==========================================
        indices =[]
        is_indexed = (int(action.flags) & int(rd.ActionFlags.Indexed)) != 0
        
        if is_indexed:
            ib_byte_size = action.numIndices * ib.byteStride
            ib_offset = ib.byteOffset + action.indexOffset * ib.byteStride
            ib_data = controller.GetBufferData(ib.resourceId, ib_offset, ib_byte_size)
            
            if ib.byteStride == 2:
                fmt = f'<{action.numIndices}H'
            elif ib.byteStride == 4:
                fmt = f'<{action.numIndices}I'
            else:
                fmt = f'<{action.numIndices}B'
                
            raw_indices = struct.unpack(fmt, ib_data)
            for idx in raw_indices:
                indices.append(idx + action.baseVertex)
        else:
            for i in range(action.numIndices):
                indices.append(action.vertexOffset + i)

        if not indices:
            print("Failed to get indices.")
            return

        min_idx = min(indices)
        max_idx = max(indices)

        # ==========================================
        # 2. 识别顶点属性槽
        # ==========================================
        pos_attr, uv_attr, norm_attr = None, None, None

        for attr in attrs:
            if not attr.used: continue
            name = attr.name.upper()
            if "POS" in name and not pos_attr:
                pos_attr = attr
            elif ("TEX" in name or "UV" in name) and not uv_attr:
                uv_attr = attr
            elif ("NORM" in name) and not norm_attr:
                norm_attr = attr

        # ==========================================
        # 3. 提取 Vertex Buffer 数据
        # ==========================================
        def get_vb_data(attr):
            if not attr: return None
            vb = vbs[attr.vertexBuffer]
            if vb.resourceId == rd.ResourceId.Null(): return None
            
            start_offset = vb.byteOffset + min_idx * vb.byteStride
            size = (max_idx - min_idx + 1) * vb.byteStride
            if size == 0: 
                size = attr.format.compByteWidth * attr.format.compCount
                
            data = controller.GetBufferData(vb.resourceId, start_offset, size)
            return (data, start_offset, vb.byteStride)

        pos_data = get_vb_data(pos_attr)
        uv_data = get_vb_data(uv_attr)
        norm_data = get_vb_data(norm_attr)

        def unpack_attr(data_tuple, attr, v_idx):
            if not data_tuple or not attr: return (0.0, 0.0, 0.0, 0.0)
            data, _, stride = data_tuple
            
            local_idx = v_idx - min_idx
            offset = local_idx * stride + attr.byteOffset
            
            width = attr.format.compByteWidth
            count = attr.format.compCount
            size = width * count
            
            if offset + size > len(data): return (0.0, 0.0, 0.0, 0.0)
                
            raw = data[offset : offset + size]
            comp_type = attr.format.compType
            
            try:
                if comp_type == rd.CompType.Float:
                    if width == 4: return struct.unpack(f'<{count}f', raw)
                    elif width == 2: return struct.unpack(f'<{count}e', raw) # Float16
                elif comp_type == rd.CompType.UNorm:
                    if width == 1: return tuple(v / 255.0 for v in struct.unpack(f'<{count}B', raw))
                    elif width == 2: return tuple(v / 65535.0 for v in struct.unpack(f'<{count}H', raw))
                elif comp_type == rd.CompType.SNorm:
                    if width == 1: return tuple(max(-1.0, v / 127.0) for v in struct.unpack(f'<{count}b', raw))
                    elif width == 2: return tuple(max(-1.0, v / 32767.0) for v in struct.unpack(f'<{count}h', raw))
            except Exception: pass
            return (0.0, 0.0, 0.0, 0.0)

        # ==========================================
        # 4. 生成 OBJ 文件
        # ==========================================
        unique_indices = sorted(list(set(indices)))
        idx_map = { v_idx : i+1 for i, v_idx in enumerate(unique_indices) }

        with open(filename, 'w', encoding='utf-8') as f:
            f.write(f"# RenderDoc Mesh Exporter\n")
            f.write(f"# Action EID: {action.eventId}\n")
            f.write(f"o Mesh_{action.eventId}\n")

            for v_idx in unique_indices:
                p = unpack_attr(pos_data, pos_attr, v_idx)
                f.write(f"v {p[0]} {p[1]} {p[2] if len(p)>2 else 0.0}\n")
                
            if uv_attr:
                for v_idx in unique_indices:
                    t = unpack_attr(uv_data, uv_attr, v_idx)
                    f.write(f"vt {t[0]} {1.0 - t[1] if len(t)>1 else 0.0}\n")
                    
            if norm_attr:
                for v_idx in unique_indices:
                    n = unpack_attr(norm_data, norm_attr, v_idx)
                    f.write(f"vn {n[0]} {n[1]} {n[2] if len(n)>2 else 0.0}\n")

            f.write("s off\n")
            
            topology = action.topology
            def write_face(i1, i2, i3):
                face_str =[]
                for idx in (i1, i2, i3):
                    comp = str(idx)
                    if uv_attr or norm_attr:
                        comp += "/" + (str(idx) if uv_attr else "")
                        if norm_attr: comp += "/" + str(idx)
                    face_str.append(comp)
                f.write(f"f {' '.join(face_str)}\n")

            if topology == rd.Topology.TriangleList:
                for i in range(0, len(indices), 3):
                    if i+2 >= len(indices): break
                    write_face(idx_map[indices[i]], idx_map[indices[i+1]], idx_map[indices[i+2]])
            elif topology == rd.Topology.TriangleStrip:
                for i in range(0, len(indices) - 2):
                    v1, v2, v3 = indices[i], indices[i+1], indices[i+2]
                    if v1 == v2 or v2 == v3 or v1 == v3: continue
                    if i % 2 != 0: v2, v3 = v3, v2 
                    write_face(idx_map[v1], idx_map[v2], idx_map[v3])
            else:
                print(f"Unsupported topology: {topology}")

        print(f"Successfully exported Mesh to: {filename}")

        # ==========================================
        # 5. 导出绑定贴图
        # ==========================================
        self.export_textures(controller, state, filename)

    def export_textures(self, controller: rd.ReplayController, state: rd.PipeState, obj_filename: str):
        textures_to_save = set()
        
        stages =[
            rd.ShaderStage.Vertex,
            rd.ShaderStage.Pixel,
            rd.ShaderStage.Geometry,
            rd.ShaderStage.Hull,
            rd.ShaderStage.Domain,
            rd.ShaderStage.Compute,
        ]

        for stage in stages:
            try:
                for res in state.GetReadOnlyResources(stage):
                    for bound in res.resources:
                        if bound.resourceId != rd.ResourceId.Null():
                            textures_to_save.add(bound.resourceId)
            except Exception:
                pass

        valid_textures = set()
        for texId in textures_to_save:
            if self.ctx.GetTexture(texId): 
                valid_textures.add(texId)

        if not valid_textures:
            print("No textures bound to current action.")
            return

        base_dir = os.path.dirname(obj_filename)
        base_name = os.path.splitext(os.path.basename(obj_filename))[0]

        print(f"Found {len(valid_textures)} bound textures, saving to PNG...")
        
        for texId in valid_textures:
            save_cfg = rd.TextureSave()
            save_cfg.resourceId = texId
            save_cfg.destType = rd.FileType.PNG
            save_cfg.mip = 0
            save_cfg.slice.sliceIndex = 0
            save_cfg.alpha = rd.AlphaMapping.Preserve
            
            tex_filename = os.path.join(base_dir, f"{base_name}_tex_{texId.id}.png")
            controller.SaveTexture(save_cfg, tex_filename)
            print(f"Saved texture: {tex_filename}")

def register(version: str, ctx: qrd.CaptureContext):
    return MeshExporterExtension(ctx, version)