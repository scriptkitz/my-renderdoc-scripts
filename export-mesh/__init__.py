import os
import struct
import renderdoc as rd
import qrenderdoc as qrd

# 兼容不同的 PySide 版本 (RenderDoc在不同版本中可能使用PySide2或PySide6)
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
        
        # 在UI的 "Tools" 或 "Window" 下添加菜单项
        self.ctx.Window().AddPluginMenuItem("Export Current Mesh & Textures (OBJ)", self.export_mesh_cb)

    def OnCaptureLoaded(self): pass
    def OnCaptureClosed(self): pass
    def OnSelectedEventChanged(self, event): pass
    def OnEventChanged(self, event): pass

    def export_mesh_cb(self, ctx: qrd.CaptureContext, data: str):
        """点击菜单时的回调函数 (运行在UI线程)"""
        if not self.ctx.IsCaptureLoaded():
            QMessageBox.warning(None, "Error", "No capture is currently loaded!")
            return
            
        draw = self.ctx.CurDrawcall()
        if not draw:
            QMessageBox.warning(None, "Error", "No drawcall selected!")
            return

        if draw.numIndices == 0:
            QMessageBox.warning(None, "Error", "Current drawcall has no indices/vertices.")
            return

        # 弹出保存文件对话框 (必须在UI主线程执行)
        filename, _ = QFileDialog.getSaveFileName(None, "Save Mesh as OBJ", "", "OBJ Files (*.obj)")
        if not filename:
            return
            
        # 由于读取Buffer涉及到与Replay程序的通信，必须在后台线程异步执行
        self.ctx.Replay().AsyncInvoke("ExportMesh", lambda controller: self.do_export(controller, filename, draw))

    def do_export(self, controller: rd.ReplayController, filename: str, draw: rd.DrawcallDescription):
        """后台导出的核心逻辑"""
        state = controller.GetPipelineState()
        ib = state.GetIBuffer()
        vbs = state.GetVBuffers()
        attrs = state.GetVertexInputs()

        print(f"Exporting drawcall EID: {draw.eventId} to {filename} ...")

        # ==========================================
        # 1. 提取 Indices (索引数据)
        # ==========================================
        indices =[]
        is_indexed = (draw.flags & rd.DrawFlags.Indexed) != 0
        
        if is_indexed:
            ib_byte_size = draw.numIndices * ib.byteStride
            ib_offset = ib.byteOffset + draw.indexOffset * ib.byteStride
            # 读取底层的二进制流
            ib_data = controller.GetBufferData(ib.resourceId, ib_offset, ib_byte_size)
            
            # 解析二进制索引
            if ib.byteStride == 2:
                fmt = f'<{draw.numIndices}H'
            elif ib.byteStride == 4:
                fmt = f'<{draw.numIndices}I'
            else:
                fmt = f'<{draw.numIndices}B'
                
            raw_indices = struct.unpack(fmt, ib_data)
            # baseVertex偏移适用于 Indexed 绘制
            for idx in raw_indices:
                indices.append(idx + draw.baseVertex)
        else:
            # 对于非Indexed绘制，索引按顺序自增
            for i in range(draw.numIndices):
                indices.append(draw.vertexOffset + i)

        if not indices:
            print("Failed to get indices.")
            return

        min_idx = min(indices)
        max_idx = max(indices)

        # ==========================================
        # 2. 识别顶点属性槽 (POSITION, TEXCOORD/UV, NORMAL)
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
            
            # 优化：为了减少跨进程通信，我们仅读取引用的区间 [min_idx, max_idx]
            start_offset = vb.byteOffset + min_idx * vb.byteStride
            size = (max_idx - min_idx + 1) * vb.byteStride
            data = controller.GetBufferData(vb.resourceId, start_offset, size)
            return (data, start_offset, vb.byteStride)

        pos_data = get_vb_data(pos_attr)
        uv_data = get_vb_data(uv_attr)
        norm_data = get_vb_data(norm_attr)

        def unpack_attr(data_tuple, attr, v_idx):
            """将原始二进制字节解析为Float向量"""
            if not data_tuple or not attr: return (0.0, 0.0, 0.0, 0.0)
            data, _, stride = data_tuple
            
            local_idx = v_idx - min_idx
            offset = local_idx * stride + attr.byteOffset
            
            width = attr.format.compByteWidth
            count = attr.format.compCount
            size = width * count
            
            if offset + size > len(data):
                return (0.0, 0.0, 0.0, 0.0)
                
            raw = data[offset : offset + size]
            comp_type = attr.format.compType
            
            try:
                # Python 3.6+ 支持 'e' 代表 IEEE-754 16位半精度浮点 (Float16)
                if comp_type == rd.CompType.Float:
                    if width == 4:
                        return struct.unpack(f'<{count}f', raw)
                    elif width == 2:
                        return struct.unpack(f'<{count}e', raw)
                # 归一化无符号整型
                elif comp_type == rd.CompType.UNorm:
                    if width == 1:
                        return tuple(v / 255.0 for v in struct.unpack(f'<{count}B', raw))
                    elif width == 2:
                        return tuple(v / 65535.0 for v in struct.unpack(f'<{count}H', raw))
                # 归一化有符号整型
                elif comp_type == rd.CompType.SNorm:
                    if width == 1:
                        return tuple(max(-1.0, v / 127.0) for v in struct.unpack(f'<{count}b', raw))
                    elif width == 2:
                        return tuple(max(-1.0, v / 32767.0) for v in struct.unpack(f'<{count}h', raw))
            except Exception:
                pass
            return (0.0, 0.0, 0.0, 0.0)

        # ==========================================
        # 4. 生成 OBJ 文件
        # ==========================================
        unique_indices = sorted(list(set(indices)))
        idx_map = { v_idx : i+1 for i, v_idx in enumerate(unique_indices) } # OBJ索引是从1开始的

        with open(filename, 'w', encoding='utf-8') as f:
            f.write(f"# RenderDoc Mesh Exporter\n")
            f.write(f"# Drawcall EID: {draw.eventId}\n")
            f.write(f"o Mesh_{draw.eventId}\n")

            # 导出 Position
            for v_idx in unique_indices:
                p = unpack_attr(pos_data, pos_attr, v_idx)
                f.write(f"v {p[0]} {p[1]} {p[2] if len(p)>2 else 0.0}\n")
                
            # 导出 UV (注意OBJ在大多数引擎中的V坐标通常需要反转 1.0 - V)
            if uv_attr:
                for v_idx in unique_indices:
                    t = unpack_attr(uv_data, uv_attr, v_idx)
                    f.write(f"vt {t[0]} {1.0 - t[1] if len(t)>1 else 0.0}\n")
                    
            # 导出 Normal
            if norm_attr:
                for v_idx in unique_indices:
                    n = unpack_attr(norm_data, norm_attr, v_idx)
                    f.write(f"vn {n[0]} {n[1]} {n[2] if len(n)>2 else 0.0}\n")

            f.write("s off\n")
            
            # 生成三角形面片 (处理 TriangleList 和 TriangleStrip)
            topology = draw.topology
            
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
                    if v1 == v2 or v2 == v3 or v1 == v3: continue # 剔除退化三角形
                    # 奇数三角形调整缠绕方向
                    if i % 2 != 0: v2, v3 = v3, v2 
                    write_face(idx_map[v1], idx_map[v2], idx_map[v3])
            else:
                print(f"Unsupported topology: {topology}")

        print(f"Successfully exported Mesh to: {filename}")

        # ==========================================
        # 5. 导出绑定贴图 (支持 DX11, DX12, Vulkan, OpenGL)
        # ==========================================
        self.export_textures(controller, state, filename)


    def export_textures(self, controller: rd.ReplayController, state: rd.PipeState, obj_filename: str):
        """寻找当前管线绑定的所有贴图并导出为 PNG"""
        api = controller.GetAPIProperties().pipelineType
        textures_to_save = set()
        
        try:
            if api == rd.GraphicsAPI.D3D11:
                for srv in state.GetD3D11().pixelShader.srvs:
                    if srv.resourceResourceId != rd.ResourceId.Null(): textures_to_save.add(srv.resourceResourceId)
            elif api == rd.GraphicsAPI.Vulkan:
                for descSet in state.GetVulkan().graphics.descriptorSets:
                    for bind in descSet.bindings:
                        for el in bind.binds:
                            if el.resourceResourceId != rd.ResourceId.Null(): textures_to_save.add(el.resourceResourceId)
            elif api == rd.GraphicsAPI.OpenGL:
                for tex in state.GetOpenGL().textures:
                    if tex.resourceId != rd.ResourceId.Null(): textures_to_save.add(tex.resourceId)
            elif api == rd.GraphicsAPI.D3D12:
                for space in state.GetD3D12().graphics.spaces:
                    for root in space.roots:
                        for table in root.tables:
                            for rng in table.ranges:
                                for desc in rng.descriptors:
                                    if desc.resourceResourceId != rd.ResourceId.Null(): textures_to_save.add(desc.resourceResourceId)
        except Exception as e:
            print(f"Failed to query textures: {e}")

        if not textures_to_save:
            print("No textures bound to current drawcall.")
            return

        base_dir = os.path.dirname(obj_filename)
        base_name = os.path.splitext(os.path.basename(obj_filename))[0]

        print(f"Found {len(textures_to_save)} bound textures, saving to PNG...")
        
        for texId in textures_to_save:
            # 获取贴图信息
            tex_details = self.ctx.GetTexture(texId)
            if not tex_details: continue
            
            # 配置保存格式
            save_cfg = rd.TextureSave()
            save_cfg.resourceId = texId
            save_cfg.destType = rd.FileType.PNG
            save_cfg.mip = 0
            save_cfg.slice.sliceIndex = 0
            save_cfg.alpha = rd.AlphaMapping.Preserve
            
            # 使用 obj同名_tex_ID.png 的命名规则
            tex_filename = os.path.join(base_dir, f"{base_name}_tex_{texId.id}.png")
            controller.SaveTexture(save_cfg, tex_filename)
            print(f"Saved texture: {tex_filename}")


def register(version: str, ctx: qrd.CaptureContext):
    """RenderDoc加载插件的入口"""
    return MeshExporterExtension(ctx, version)