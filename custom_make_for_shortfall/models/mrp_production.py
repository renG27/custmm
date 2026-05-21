# custom_make_for_shortfall/models/mrp_production.py
from odoo import models, fields, api, _
from odoo.tools import float_is_zero, float_compare, float_round
import logging

_logger = logging.getLogger(__name__)

class MrpProduction(models.Model):
    _inherit = 'mrp.production'

    sale_order_id = fields.Many2one('sale.order', string='Source SO', readonly=True, copy=False, index=True)
    parent_mo_id = fields.Many2one('mrp.production', string='Parent MO', readonly=True, copy=False, index=True)
    child_mo_ids = fields.One2many('mrp.production', 'parent_mo_id', string='Child MOs')
    child_mo_count = fields.Integer(string="Child MO Count", compute='_compute_child_mo_count')
    job_order = fields.Char(string="Job Order")
    job_order_id = fields.Many2one('job.order', string="Job Order", copy=True, index=True)

    @api.depends('child_mo_ids')
    def _compute_child_mo_count(self):
        for mo in self:
            mo.child_mo_count = len(mo.child_mo_ids)

    def action_view_source_so(self):
        self.ensure_one()
        return {'type': 'ir.actions.act_window', 'res_model': 'sale.order', 'res_id': self.sale_order_id.id, 'view_mode': 'form', 'target': 'current'}

    def action_view_parent_mo(self):
        self.ensure_one()
        return {'type': 'ir.actions.act_window', 'res_model': 'mrp.production', 'res_id': self.parent_mo_id.id, 'view_mode': 'form', 'target': 'current'}

    def action_view_child_mos(self):
        self.ensure_one()
        return {'type': 'ir.actions.act_window', 'name': 'Child MOs', 'res_model': 'mrp.production', 'view_mode': 'tree,form', 'domain': [('id', 'in', self.child_mo_ids.ids)], 'context': {'default_parent_mo_id': self.id}}

    # -------------------------------------------------------------------------
    # SMART REPLENISH LOGIC (WRITE TRIGGER)
    # -------------------------------------------------------------------------
    def write(self, vals):
        res = super(MrpProduction, self).write(vals)
        for mo in self:
            if mo.state in ['confirmed', 'progress'] and 'move_raw_ids' in vals:
                _logger.info("BATCH REPLENISH: Triggered by write on MO %s", mo.name)
                mo._check_and_replenish_components()
        return res

    def action_confirm(self):
        for mo in self:
            if mo.job_order and not mo.job_order_id:
                job_order_rec = self.env['job.order'].search([('name', '=', mo.job_order)], limit=1)
                if not job_order_rec:
                    job_order_rec = self.env['job.order'].create({
                        'name': mo.job_order,
                        'source_document': 'mrp.production,%s' % mo.id 
                    })
                mo.job_order_id = job_order_rec.id
            
            if hasattr(mo, 'action_sync_uom_bom'):
                mo.action_sync_uom_bom()

            mo.move_raw_ids.write({'procure_method': 'make_to_stock'})
        
        res = super(MrpProduction, self).action_confirm()
        
        for mo in self:
            auto_pickings = self.env['stock.picking'].search([
                ('origin', '=', mo.name),
                ('state', 'not in', ('done', 'cancel'))
            ])
            
            if auto_pickings:
                auto_pickings.mapped('move_ids').write({'move_dest_ids': [(5, 0, 0)]})
                auto_pickings.action_cancel()
                try:
                    auto_pickings.sudo().unlink()
                except:
                    pass 
            
            mo._check_and_replenish_components()
            
        return res

    # -------------------------------------------------------------------------
    # MANUAL BUTTONS
    # -------------------------------------------------------------------------
    def action_manual_replenish(self):
        for mo in self:
            _logger.info(">>> MANUAL REPLENISH TRIGGERED BY USER for MO: %s <<<", mo.name)
            mo._check_and_replenish_components()
            mo.message_post(body="Logika Replenish (Batch Mode) dijalankan secara Manual oleh User.")
        return True
        
    def action_auto_assign_lots(self):
        self._precision_action_assign()
        return True

    # -------------------------------------------------------------------------
    # MODULE 1: THE PRECISION ASSIGN (FORCE RESERVE)
    # -------------------------------------------------------------------------
    def _precision_action_assign(self):
        for mo in self:
            mo.action_assign() 
            
            moves = mo.move_raw_ids.filtered(lambda m: m.state not in ('done', 'cancel') and m.product_id.type == 'product')
            for move in moves:
                rounding = move.product_uom.rounding
                butuh = float_round(move.product_uom_qty, precision_rounding=rounding)
                dapat = float_round(move.reserved_availability, precision_rounding=rounding)
                kurang = float_round(butuh - dapat, precision_rounding=rounding)
                
                if kurang > 0:
                    quants_meja = self.env['stock.quant'].search([
                        ('product_id', '=', move.product_id.id),
                        ('location_id', '=', move.location_id.id),
                    ], order='lot_id desc, in_date asc')
                    
                    for quant in quants_meja:
                        if kurang <= 0:
                            break
                            
                        free_qty_base = quant.quantity - quant.reserved_quantity
                        if free_qty_base <= 0:
                            continue
                            
                        free_qty_move_uom = move.product_id.uom_id._compute_quantity(free_qty_base, move.product_uom)
                        free_qty_bersih = float_round(free_qty_move_uom, precision_rounding=rounding)
                        
                        if free_qty_bersih > 0:
                            take_qty = min(free_qty_bersih, kurang)
                            try:
                                move._update_reserved_quantity(take_qty, take_qty, move.location_id, lot_id=quant.lot_id, strict=True)
                                kurang = float_round(kurang - take_qty, precision_rounding=rounding)
                            except Exception as e:
                                _logger.warning("Gagal force reserve untuk %s: %s", move.product_id.name, str(e))
                                
            mo.move_raw_ids._compute_reserved_availability()

    # -------------------------------------------------------------------------
    # MODULE 2: CORE REPLENISH FUNCTION (SPB & PR RADAR)
    # -------------------------------------------------------------------------
    def _check_and_replenish_components(self, specific_moves=None):
        self.ensure_one()
        _logger.info(">>> MEMULAI PIPELINE REPLENISH UNTUK MO: %s <<<", self.name)

        moves = self.move_raw_ids.filtered(lambda m: m.state not in ('done', 'cancel') and m.product_id.type == 'product')
        if not moves:
            return True

        self._precision_action_assign()

        product_ids = moves.mapped('product_id.id')
        job_order_id = self.job_order_id.id if hasattr(self, 'job_order_id') else False

        domain_mo = [('job_order_id', '=', job_order_id), ('product_id', 'in', product_ids), ('id', '!=', self.id), ('state', '!=', 'cancel')]
        child_mos = self.env['mrp.production'].search(domain_mo)
        map_child_mo_qty = {mo.product_id.id: sum(m.product_qty for m in child_mos if m.product_id.id == mo.product_id.id) for mo in child_mos}

        domain_pr = [('job_order_id', '=', job_order_id), ('product_id', 'in', product_ids), ('request_id.state', 'not in', ['rejected', 'done'])]
        pr_lines = self.env['purchase.request.line'].search(domain_pr)
        map_pr_lines_obj = {line.product_id.id: line for line in pr_lines}

        existing_pr = self.env['purchase.request'].sudo().search([('origin', '=', self.name), ('state', 'not in', ['rejected', 'done'])], limit=1)

        warehouse = self.picking_type_id.warehouse_id
        main_loc = warehouse.lot_stock_id
        pre_prod_loc = self.location_src_id

        active_moves_otw = self.env['stock.move'].search([
            ('picking_id.origin', '=', self.name),
            ('picking_id.location_dest_id', '=', pre_prod_loc.id),
            ('picking_id.state', 'not in', ('done', 'cancel')),
            ('state', 'not in', ('done', 'cancel', 'draft')),
            ('product_id', 'in', product_ids)
        ])

        buy_route = self.env.ref('purchase_stock.route_warehouse0_buy', raise_if_not_found=False)
        
        lines_to_create = [] 
        lines_to_update = {} 
        lines_to_delete = [] 
        moves_to_transfer = []
        
        # Ambil Group ID dari MO saat ini
        mo_group_id = self.procurement_group_id.id if hasattr(self, 'procurement_group_id') and self.procurement_group_id else False

        for move in moves:
            pid = move.product_id.id
            rounding = move.product_uom.rounding
            required_qty = move.product_uom_qty
            planned_mo = map_child_mo_qty.get(pid, 0.0)
            
            sudah_di_reserve = float_round(move.reserved_availability, precision_rounding=rounding)
            kekurangan_di_meja = float_round(required_qty - sudah_di_reserve, precision_rounding=rounding)

            if kekurangan_di_meja <= 0:
                _logger.info("  -> AMAN (FULL RESERVED: %s) untuk %s", sudah_di_reserve, move.product_id.name)
            else:
                on_the_way_fisik = sum(m.product_uom_qty for m in active_moves_otw if m.product_id.id == pid)
                on_the_way = float_round(on_the_way_fisik, precision_rounding=rounding)
                kurang_net = float_round(kekurangan_di_meja - on_the_way, precision_rounding=rounding)

                if kurang_net <= 0:
                    _logger.info("  -> AMAN (OTW) %s: Kurang %s, OTW %s", move.product_id.name, kekurangan_di_meja, on_the_way)
                else:
                    quants_pusat = self.env['stock.quant'].search([('product_id', '=', pid), ('location_id', 'child_of', main_loc.id)])
                    free_di_pusat_fisik = sum(q.quantity - q.reserved_quantity for q in quants_pusat)
                    free_pusat = move.product_id.uom_id._compute_quantity(free_di_pusat_fisik, move.product_uom)
                    
                    bisa_ditarik = float_round(min(kurang_net, free_pusat), precision_rounding=rounding)

                    if bisa_ditarik > 0:
                        moves_to_transfer.append((0, 0, {
                            'name': move.product_id.display_name, 'product_id': pid,
                            'product_uom_qty': bisa_ditarik, 'product_uom': move.product_uom.id,
                            'location_id': main_loc.id, 'location_dest_id': pre_prod_loc.id,
                            'origin': self.name,
                            'move_dest_ids': [(4, move.id)],
                            # 👇 INI DIA BARIS YANG KETINGGALAN DI LEVEL STOCK MOVE 👇
                            'group_id': mo_group_id,
                        }))

                    net_shortfall_needed = float_round(kurang_net - bisa_ditarik, precision_rounding=rounding)
                    net_shortfall_needed = float_round(net_shortfall_needed - planned_mo, precision_rounding=rounding)
                    if float_compare(net_shortfall_needed, 0.0, precision_rounding=rounding) <= 0:
                        net_shortfall_needed = 0.0

                    _logger.info("  -> TINDAKAN %s: Butuh %s | Reserved %s | Tarik Pusat %s | PR %s", 
                                 move.product_id.name, required_qty, sudah_di_reserve, bisa_ditarik, net_shortfall_needed)

                    target_line = map_pr_lines_obj.get(pid)
                    if target_line:
                        current_pr_qty = target_line.product_qty
                        if net_shortfall_needed > 0:
                            if target_line.request_id.state == 'draft' and float_compare(current_pr_qty, net_shortfall_needed, precision_rounding=rounding) != 0:
                                lines_to_update[target_line.id] = net_shortfall_needed
                        else:
                            if target_line.request_id.state == 'draft':
                                lines_to_delete.append(target_line.id)
                    else:
                        if net_shortfall_needed > 0:
                            bom = self.env['mrp.bom']._bom_find(move.product_id, company_id=self.company_id.id, bom_type='normal')[move.product_id]
                            if bom:
                                self._create_child_mo_direct(move, net_shortfall_needed, bom)
                            elif buy_route and buy_route in move.product_id.route_ids:
                                lines_to_create.append((0, 0, {
                                    'product_id': pid, 'product_qty': net_shortfall_needed,
                                    'product_uom_id': move.product_uom.id, 'name': move.product_id.display_name,
                                }))

        # =========================================================
        # TAHAP 3: EKSEKUSI PEMBUATAN DOKUMEN
        # =========================================================
        
        # A. Eksekusi SPB
        if moves_to_transfer:
            picking_type = self.env['stock.picking.type'].search([('name', '=', 'SPB'), ('code', '=', 'internal'), ('warehouse_id', '=', warehouse.id)], limit=1)
            
            if not picking_type:
                picking_type = self.env['stock.picking.type'].search([('code', '=', 'internal'), ('warehouse_id', '=', warehouse.id)], limit=1)
            
            if picking_type:
                spb_vals = {
                    'picking_type_id': picking_type.id, 'location_id': main_loc.id,
                    'location_dest_id': pre_prod_loc.id, 'origin': self.name,
                    'move_ids_without_package': moves_to_transfer,
                    'group_id': mo_group_id, # Group ID di level Picking Header
                }
                if job_order_id: spb_vals['job_order_id'] = job_order_id

                spb = self.env['stock.picking'].sudo().create(spb_vals)
                spb.action_confirm()
                _logger.info("Berhasil membuat SPB (Internal Transfer): %s", spb.name)

        # B. Eksekusi PR
        if lines_to_update:
            for lid, qty in lines_to_update.items():
                self.env['purchase.request.line'].browse(lid).sudo().write({'product_qty': qty})
        
        if lines_to_delete:
            self.env['purchase.request.line'].browse(lines_to_delete).sudo().unlink()

        if lines_to_create:
            if existing_pr:
                existing_pr.sudo().write({'line_ids': lines_to_create})
            else:
                pr_vals = {
                    'requested_by': self.env.user.id, 'origin': self.name,
                    'description': f"Auto PR for MO {self.name}", 'line_ids': lines_to_create,
                }
                if job_order_id: pr_vals['job_order_id'] = job_order_id
                self.env['purchase.request'].sudo().create(pr_vals)

        return True
        
    def _create_child_mo_direct(self, move, qty, bom):
        try:
            child_mo = self.env['mrp.production'].create({
                'product_id': move.product_id.id, 
                'product_uom_id': move.product_uom.id, 
                'product_qty': qty,
                'bom_id': bom.id, 
                'picking_type_id': bom.picking_type_id.id, 
                'origin': self.name,
                'company_id': self.company_id.id, 
                'parent_mo_id': self.id,
                'sale_order_id': self.sale_order_id.id,
                'job_order_id': self.job_order_id.id,
            })
            child_mo.action_confirm()
            _logger.info("Created Child MO %s for product %s", child_mo.name, move.product_id.name)
        except Exception as e:
            _logger.error("Failed create Child MO: %s", str(e))

    # -------------------------------------------------------------------------
    # UTILS (Reset Logic)
    # -------------------------------------------------------------------------
    def action_force_reset_to_progress(self):
        for mo in self:
            if mo.state != 'to_close': continue
            mo.qty_producing = 0.0
            for move in mo.move_raw_ids:
                move.quantity_done = 0.0
                for line in move.move_line_ids: line.qty_done = 0.0
            try: mo.do_unreserve()
            except: pass
            mo.write({'state': 'confirmed'})
            mo.action_assign()
        return True

    def action_reset_to_draft(self):
        for production in self:
            if production.state != 'cancel':
                continue
                
            production.write({'state': 'draft', 'qty_producing': 0.0})
            
            # ========================================================
            # PEMBERSIH SPB ZOMBIE
            # ========================================================
            linked_pickings = self.env['stock.picking'].search([
                ('origin', '=', production.name),
                ('state', 'not in', ['done', 'cancel'])
            ])
            if linked_pickings:
                linked_pickings.mapped('move_ids').write({'move_dest_ids': [(5,0,0)]})
                linked_pickings.action_cancel()
            
            all_moves = production.move_raw_ids | production.move_finished_ids
            for move in all_moves:
                if move.state == 'cancel':
                    try: 
                        move.sudo().unlink()
                    except: 
                        move.sudo().write({'raw_material_production_id': False, 'production_id': False})
            
            production.message_post(body="🔄 MO telah di-reset kembali ke Draft. Semua SPB lama otomatis dibatalkan.")
            
        return True

class MrpImmediateProduction(models.TransientModel):
    _inherit = 'mrp.immediate.production'

    def process(self):
        for immediate_line in self.immediate_production_line_ids:
            mo = immediate_line.production_id
            for move in mo.move_raw_ids.filtered(lambda m: m.has_tracking != 'none' and m.state not in ('done', 'cancel')):
                for move_line in move.move_line_ids:
                    if move_line.lot_id and move_line.qty_done == 0:
                        move_line.qty_done = move_line.reserved_uom_qty
        
        return super(MrpImmediateProduction, self).process()